// Command deskosctl validates, plans and renders DeskOS workstation
// definitions. It is the artifact-factory CLI: it never builds, pushes or
// touches running endpoints. `track` is the one subcommand that reads the
// network, and it is a maintenance step for a person to act on: it never
// changes a Plan by itself.
package main

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"strings"

	"github.com/deskosproject/deskos-core/cmd/deskosctl/track"
	"github.com/deskosproject/deskos-core/internal/backends/containerfile"
	"github.com/deskosproject/deskos-core/internal/compiler"
	"github.com/deskosproject/deskos-core/internal/compose"
	"github.com/deskosproject/deskos-core/internal/corefs"
	"github.com/deskosproject/deskos-core/internal/model"
	"github.com/deskosproject/deskos-core/internal/sbom"
	"github.com/deskosproject/deskos-core/internal/textplan"
)

const usage = `deskosctl compiles DeskOS workstation definitions into build contexts.

Usage:
  deskosctl validate [--no-core] [ROOT...]
  deskosctl plan [--no-core] ROOT... --workstation NAME [--format text|json]
  deskosctl render [--no-core] ROOT... --workstation NAME --backend containerfile --output DIR
  deskosctl sbom [--no-core] ROOT... --workstation NAME [--output FILE]
  deskosctl track [--fresh] [--write] [--moves-out FILE] [--list-pins-json] [--rules FILE] ROOT...
  deskosctl core export DIR
  deskosctl version

DeskOS Core is embedded in this binary and loaded by default; ROOT... are an
organization's own resources, layered on top. A ROOT is a directory (searched
recursively for *.yaml and *.yml) or a single resource file. --no-core drops
the embedded Core, to compile against a Core tree you pass yourself.
`

// Exit codes.
const (
	exitOK      = 0
	exitInvalid = 1
	exitUsage   = 2
)

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

type usageError struct{ msg string }

func (e usageError) Error() string { return e.msg }

func run(args []string, stdout, stderr io.Writer) int {
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" || args[0] == "help" {
		fmt.Fprint(stdout, usage)
		if len(args) == 0 {
			return exitUsage
		}
		return exitOK
	}
	var err error
	switch args[0] {
	case "validate":
		err = cmdValidate(args[1:], stdout, stderr)
	case "plan":
		err = cmdPlan(args[1:], stdout)
	case "render":
		err = cmdRender(args[1:], stdout)
	case "sbom":
		err = cmdSBOM(args[1:], stdout)
	case "track":
		err = cmdTrack(args[1:], stdout)
	case "core":
		err = cmdCore(args[1:], stdout)
	case "version":
		if len(args) > 1 {
			err = usageError{"version takes no arguments"}
			break
		}
		fmt.Fprint(stdout, versionString())
	default:
		err = usageError{fmt.Sprintf("unknown command %q", args[0])}
	}
	var ue usageError
	switch {
	case err == nil:
		return exitOK
	case errors.As(err, &ue):
		fmt.Fprintf(stderr, "deskosctl: %s\n\n%s", ue.msg, usage)
		return exitUsage
	default:
		reportError(stderr, err)
		return exitInvalid
	}
}

// validateMovesOutPath resolves the real parent directory, rejects output
// paths that cannot be written before Apply, and rejects input collisions.
func validateMovesOutPath(path string, inputs []string) (string, error) {
	if path == "" {
		return "", errors.New("--moves-out path is empty")
	}
	trimmed := strings.TrimRight(path, string(os.PathSeparator))
	if trimmed == "" {
		return "", fmt.Errorf("--moves-out %s must name a file", path)
	}
	index := strings.LastIndexAny(trimmed, `/\`)
	rawParent := "."
	base := trimmed
	if index >= 0 {
		rawParent = trimmed[:index]
		if rawParent == "" {
			rawParent = string(os.PathSeparator)
		}
		base = trimmed[index+1:]
	}
	if base == "" || base == "." || base == ".." {
		return "", fmt.Errorf("--moves-out %s must name a file", path)
	}
	resolvedParent, err := filepath.EvalSymlinks(rawParent)
	if err != nil {
		return "", fmt.Errorf("--moves-out directory %s: %w", rawParent, err)
	}
	parentAbs, err := filepath.Abs(resolvedParent)
	if err != nil {
		return "", fmt.Errorf("--moves-out directory %s: %w", resolvedParent, err)
	}
	parentInfo, err := os.Stat(parentAbs)
	if err != nil {
		return "", fmt.Errorf("--moves-out directory %s: %w", parentAbs, err)
	}
	if !parentInfo.IsDir() {
		return "", fmt.Errorf("--moves-out parent %s is not a directory", parentAbs)
	}
	destination := filepath.Join(parentAbs, base)
	if info, err := os.Lstat(destination); err == nil {
		if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
			return "", fmt.Errorf("--moves-out %s must be a regular file path", path)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", fmt.Errorf("--moves-out %s: %w", path, err)
	}
	outInfo, outErr := os.Stat(destination)
	for _, input := range inputs {
		if input == "" {
			continue
		}
		inAbs, err := filepath.Abs(input)
		if err != nil {
			return "", fmt.Errorf("--moves-out input %s: %w", input, err)
		}
		if filepath.Clean(inAbs) == filepath.Clean(destination) {
			return "", fmt.Errorf("--moves-out %s collides with input file %s", path, input)
		}
		if outErr == nil {
			if inInfo, err := os.Stat(inAbs); err == nil && os.SameFile(outInfo, inInfo) {
				return "", fmt.Errorf("--moves-out %s collides with input file %s", path, input)
			}
		}
	}
	return destination, nil
}

// cmdTrack checks checksum-pinned artifacts and platform image digests against upstream.
func cmdTrack(args []string, stdout io.Writer) error {
	fs := newFlags("track")
	fresh := fs.Bool("fresh", false, "also resolve newer releases and platform image tags")
	write := fs.Bool("write", false, "move the pins that resolve to a newer release or digest")
	movesOut := fs.String("moves-out", "", "write the moved pins as deterministic JSON")
	listPinsJSON := fs.Bool("list-pins-json", false, "write the decoded pins as deterministic JSON to stdout without network or writes")
	rulesPath := fs.String("rules", "track.yaml", "curated release and platform image rules")
	token := os.Getenv("GITHUB_TOKEN")
	roots, err := parse(fs, args)
	if err != nil {
		return err
	}
	if len(roots) == 0 {
		return usageError{"track needs at least one resource root"}
	}
	if *movesOut != "" && !*write {
		return usageError{"--moves-out needs --write"}
	}
	if *listPinsJSON && (*write || *fresh || *movesOut != "") {
		return usageError{"--list-pins-json cannot be combined with --fresh, --write or --moves-out"}
	}
	var rules []track.Rule
	var images []track.ImageRule
	if *write || *fresh || *listPinsJSON {
		// Without the rules file the check still verifies hashes and platform digests.
		if _, statErr := os.Stat(*rulesPath); statErr == nil {
			cfg, loadErr := track.LoadConfig(*rulesPath)
			if loadErr != nil {
				return loadErr
			}
			rules, images = cfg.Rules, cfg.Images
		} else if *write {
			return usageError{"--write needs " + *rulesPath}
		}
	}
	if *listPinsJSON {
		pins, err := track.Find(roots)
		if err != nil {
			return err
		}
		cwd, err := os.Getwd()
		if err != nil {
			return err
		}
		normalized := make([]track.Pin, len(pins))
		for i, pin := range pins {
			normalized[i] = pin
			rel, relErr := filepath.Rel(cwd, pin.File)
			if relErr == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(os.PathSeparator)) && !filepath.IsAbs(rel) {
				normalized[i].File = filepath.ToSlash(rel)
			}
		}
		if err := track.WritePinList(stdout, normalized, images); err != nil {
			return fmt.Errorf("cannot write pin list: %w", err)
		}
		return nil
	}
	movesOutResolved := ""
	if *movesOut != "" {
		files, err := track.InputFiles(roots)
		if err != nil {
			return err
		}
		inputs := append([]string{*rulesPath}, files...)
		movesOutResolved, err = validateMovesOutPath(*movesOut, inputs)
		if err != nil {
			return err
		}
	}
	results, err := track.Check(roots, track.Options{Fresh: *fresh, Token: token, Rules: rules, Images: images})
	if err != nil {
		return err
	}
	if len(results) == 0 {
		fmt.Fprintln(stdout, "no checksum-pinned resources found")
		return nil
	}
	var drifted int
	for _, r := range results {
		where := fmt.Sprintf("%s:%d", r.Pin.File, r.Pin.VersionLine())
		if r.Pin.Kind == track.ImagePin {
			if r.DigestErr != nil {
				drifted++
				fmt.Fprintf(stdout, "%s %s %s DIGEST MISSING: %v\n", where, r.Pin.Image, r.Pin.Digest, r.DigestErr)
			} else {
				fmt.Fprintf(stdout, "%s %s %s ok\n", where, r.Pin.Image, r.Pin.Digest)
			}
			if r.FreshErr != nil {
				drifted++
				fmt.Fprintf(stdout, "%s %s upstream unknown: %v\n", where, r.Pin.Image, r.FreshErr)
			} else if r.Movable() {
				drifted++
				version := ""
				if r.LatestVersionLabel != "" {
					version = ", version " + r.LatestVersionLabel
				}
				marker := ""
				if r.NeedsEntitledConfirmation {
					marker = " needs-entitled-confirmation"
				}
				fmt.Fprintf(stdout, "%s %s upstream has %s (%s%s)%s\n", where, r.Pin.Image, r.LatestDigest, r.LatestDigestType, version, marker)
			} else if r.LatestDigest != "" {
				fmt.Fprintf(stdout, "%s %s up to date at %s (%s)\n", where, r.Pin.Image, r.Pin.Digest, r.LatestDigestType)
			} else if r.Note != "" {
				fmt.Fprintf(stdout, "%s %s: %s\n", where, r.Pin.Image, r.Note)
			}
			continue
		}
		switch {
		case r.HashErr != nil:
			drifted++
			fmt.Fprintf(stdout, "%s %s sha256 MISMATCH: %v\n", where, r.Pin.Version, r.HashErr)
		default:
			fmt.Fprintf(stdout, "%s %s sha256 ok\n", where, r.Pin.Version)
		}
		if r.FreshErr != nil {
			drifted++
			fmt.Fprintf(stdout, "%s upstream unknown: %v\n", where, r.FreshErr)
		} else if r.Newer() {
			if r.Movable() {
				drifted++
				fmt.Fprintf(stdout, "%s upstream has %s (version %s)\n", where, r.LatestTag, r.LatestVersion)
			} else {
				fmt.Fprintf(stdout, "%s upstream has %s: %s\n", where, r.LatestTag, r.Note)
			}
		}
	}
	if *write {
		for _, r := range results {
			if r.HashErr != nil || r.DigestErr != nil || r.FreshErr != nil {
				return errors.New("refusing to write while a pin check failed")
			}
		}
		if *movesOut != "" {
			files, err := track.InputFiles(roots)
			if err != nil {
				return err
			}
			inputs := append([]string{*rulesPath}, files...)
			for _, r := range results {
				inputs = append(inputs, r.Pin.File)
			}
			movesOutResolved, err = validateMovesOutPath(*movesOut, inputs)
			if err != nil {
				return err
			}
		}
		moved, moves, err := track.ApplyWithMoves(results)
		if err != nil {
			return err
		}
		if *movesOut != "" {
			cwd, err := os.Getwd()
			if err != nil {
				return err
			}
			normalized := make([]track.Move, len(moves))
			for i, move := range moves {
				normalized[i] = move
				rel, relErr := filepath.Rel(cwd, move.File)
				if relErr == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(os.PathSeparator)) && !filepath.IsAbs(rel) {
					normalized[i].File = filepath.ToSlash(rel)
				}
			}
			if err := track.WriteMoves(movesOutResolved, normalized); err != nil {
				return fmt.Errorf("pins were moved but writing moves JSON %s failed: %w", movesOutResolved, err)
			}
		}
		fmt.Fprintf(stdout, "moved %d pin(s)\n", moved)
		drifted -= moved
	}
	if drifted > 0 {
		return fmt.Errorf("%d pin(s) need attention", drifted)
	}
	return nil
}

func reportError(w io.Writer, err error) {
	var list model.ErrorList
	if errors.As(err, &list) {
		msgs := list.Messages()
		for _, m := range msgs {
			fmt.Fprintf(w, "error: %s\n\n", indentRest(m))
		}
		fmt.Fprintf(w, "%d error(s)\n", len(msgs))
		return
	}
	fmt.Fprintf(w, "error: %s\n", indentRest(err.Error()))
}

func indentRest(s string) string { return strings.ReplaceAll(s, "\n", "\n       ") }

// parse accepts flags before, between or after positional arguments.
func parse(fs *flag.FlagSet, args []string) ([]string, error) {
	var pos []string
	for {
		if err := fs.Parse(args); err != nil {
			return nil, usageError{err.Error()}
		}
		args = fs.Args()
		if len(args) == 0 {
			return pos, nil
		}
		pos = append(pos, args[0])
		args = args[1:]
	}
}

func newFlags(name string) *flag.FlagSet {
	fs := flag.NewFlagSet(name, flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	return fs
}

// load composes the resource roots, prepending the embedded DeskOS Core
// unless noCore is set. The returned cleanup removes the materialized Core.
func load(roots []string, noCore bool) (*compiler.Compiler, *compose.Catalog, []string, func(), error) {
	all := roots
	cleanup := func() {}
	if !noCore {
		tmp, err := os.MkdirTemp("", "deskos-core-")
		if err != nil {
			return nil, nil, nil, cleanup, err
		}
		cleanup = func() { os.RemoveAll(tmp) }
		core, err := corefs.Materialize(tmp)
		if err != nil {
			cleanup()
			return nil, nil, nil, func() {}, err
		}
		all = append([]string{core}, roots...)
	}
	if len(all) == 0 {
		return nil, nil, nil, cleanup, usageError{"at least one resource root is required"}
	}
	c, err := compiler.New()
	if err != nil {
		cleanup()
		return nil, nil, nil, func() {}, err
	}
	cat, err := c.Load(all)
	if err != nil {
		cleanup()
		return nil, nil, nil, func() {}, err
	}
	return c, cat, all, cleanup, nil
}

// cmdCore writes the embedded Core so it can be inspected or pinned.
func cmdCore(args []string, stdout io.Writer) error {
	if len(args) == 0 || args[0] != "export" {
		return usageError{"usage: deskosctl core export DIR"}
	}
	if len(args) != 2 {
		return usageError{"core export takes exactly one output directory"}
	}
	root, err := corefs.Materialize(args[1])
	if err != nil {
		return err
	}
	fmt.Fprintf(stdout, "wrote the embedded DeskOS Core to %s\n", root)
	return nil
}

func cmdValidate(args []string, stdout, stderr io.Writer) error {
	fs := newFlags("validate")
	noCore := fs.Bool("no-core", false, "do not load the embedded DeskOS Core")
	roots, err := parse(fs, args)
	if err != nil {
		return err
	}
	c, cat, _, cleanup, err := load(roots, *noCore)
	defer cleanup()
	var errs model.ErrorList
	errs.Add(err)
	if cat == nil {
		return errs.Err()
	}
	errs.Add(c.ValidateReferences(cat))
	names := compiler.Workstations(cat)
	var warnings []string
	for _, ws := range names {
		p, err := c.Plan(cat, ws)
		if err != nil {
			errs.Add(fmt.Errorf("Workstation/%s: %w", ws, err))
			continue
		}
		for _, w := range p.Warnings {
			warnings = append(warnings, fmt.Sprintf("warning: Workstation/%s: %s", ws, w))
		}
	}
	if err := errs.Err(); err != nil {
		return err
	}
	for _, w := range warnings {
		fmt.Fprintln(stderr, w)
	}
	fmt.Fprintf(stdout, "ok: %d workstation(s) compose cleanly", len(names))
	if len(names) > 0 {
		fmt.Fprintf(stdout, ": %s", strings.Join(names, ", "))
	}
	fmt.Fprintln(stdout)
	return nil
}

func cmdPlan(args []string, stdout io.Writer) error {
	fs := newFlags("plan")
	ws := fs.String("workstation", "", "workstation to plan")
	format := fs.String("format", "text", "output format: text or json")
	noCore := fs.Bool("no-core", false, "do not load the embedded DeskOS Core")
	roots, err := parse(fs, args)
	if err != nil {
		return err
	}
	if *ws == "" {
		return usageError{"--workstation is required"}
	}
	if *format != "text" && *format != "json" {
		return usageError{fmt.Sprintf("unknown format %q", *format)}
	}
	c, cat, _, cleanup, err := load(roots, *noCore)
	defer cleanup()
	if err != nil {
		return err
	}
	p, err := c.Plan(cat, *ws)
	if err != nil {
		return err
	}
	if *format == "json" {
		b, err := p.JSON()
		if err != nil {
			return err
		}
		_, err = stdout.Write(b)
		return err
	}
	return textplan.Write(stdout, p)
}

func cmdRender(args []string, stdout io.Writer) error {
	fs := newFlags("render")
	ws := fs.String("workstation", "", "workstation to render")
	backend := fs.String("backend", containerfile.Name, "artifact backend")
	output := fs.String("output", "", "output directory for the build context")
	noCore := fs.Bool("no-core", false, "do not load the embedded DeskOS Core")
	roots, err := parse(fs, args)
	if err != nil {
		return err
	}
	if *ws == "" || *output == "" {
		return usageError{"--workstation and --output are required"}
	}
	if *backend != containerfile.Name {
		return usageError{fmt.Sprintf("unknown backend %q (available: %s)", *backend, containerfile.Name)}
	}
	c, cat, allRoots, cleanup, err := load(roots, *noCore)
	defer cleanup()
	if err != nil {
		return err
	}
	p, err := c.Plan(cat, *ws)
	if err != nil {
		return err
	}
	static, err := systemFiles(allRoots)
	if err != nil {
		return err
	}
	files, err := containerfile.Render(p, static...)
	if err != nil {
		return err
	}
	if err := containerfile.WriteDir(*output, files); err != nil {
		return err
	}
	fmt.Fprintf(stdout, "rendered %s (%d files) to %s\n", p.Workstation.Name, len(files), *output)
	return nil
}

// cmdSBOM writes the declared CycloneDX SBOM of one workstation: the
// inputs the Plan selects, not the contents of a built image.
func cmdSBOM(args []string, stdout io.Writer) error {
	fs := newFlags("sbom")
	ws := fs.String("workstation", "", "workstation to build the SBOM for")
	output := fs.String("output", "", "write the SBOM to FILE instead of stdout")
	noCore := fs.Bool("no-core", false, "do not load the embedded DeskOS Core")
	roots, err := parse(fs, args)
	if err != nil {
		return err
	}
	if *ws == "" {
		return usageError{"--workstation is required"}
	}
	c, cat, _, cleanup, err := load(roots, *noCore)
	defer cleanup()
	if err != nil {
		return err
	}
	p, err := c.Plan(cat, *ws)
	if err != nil {
		return err
	}
	b, err := sbom.Build(p)
	if err != nil {
		return err
	}
	if *output == "" {
		_, err = stdout.Write(b)
		return err
	}
	if err := os.WriteFile(*output, b, 0o644); err != nil {
		return err
	}
	fmt.Fprintf(stdout, "wrote the declared SBOM of %s to %s\n", p.Workstation.Name, *output)
	return nil
}

// systemFiles loads the reviewed static base files. Exactly one resource root
// may carry the tree; with the embedded Core that is the materialized Core
// root, and a second root that also has one is rejected. With --no-core the
// caller passes the Core tree itself, so the tree may be in either argument.
func systemFiles(roots []string) ([]containerfile.File, error) {
	var candidates []string
	for _, root := range roots {
		info, err := os.Stat(root)
		if err != nil {
			return nil, err
		}
		if !info.IsDir() {
			continue
		}
		dir := filepath.Join(root, "system_files")
		if _, err := os.Stat(dir); err == nil {
			if _, err := os.Stat(filepath.Join(root, "profiles/deskos-core.yaml")); err != nil {
				return nil, fmt.Errorf("system_files is only allowed in the Core root, not %s", root)
			}
			candidates = append(candidates, dir)
		} else if !os.IsNotExist(err) {
			return nil, err
		}
	}
	if len(candidates) > 1 {
		return nil, fmt.Errorf("system_files is defined in more than one resource root; keep it in the Core root only")
	}
	if len(candidates) == 0 {
		return nil, nil
	}
	dir := candidates[0]
	info, err := os.Stat(dir)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() {
		return nil, fmt.Errorf("%s is not a directory", dir)
	}
	var files []containerfile.File
	err = filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			return nil
		}
		rel, err := filepath.Rel(dir, p)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if !allowedSystemFile(rel) {
			return fmt.Errorf("system_files/%s: only systemd drop-ins and tmpfiles.d entries are allowed", rel)
		}
		if !d.Type().IsRegular() {
			return fmt.Errorf("system_files/%s is not a regular file", rel)
		}
		data, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		if strings.Contains(rel, "/tmpfiles.d/") {
			if err := validateTmpfiles(rel, data); err != nil {
				return err
			}
		} else if err := validateDropin(rel, data); err != nil {
			return err
		}
		files = append(files, containerfile.File{
			Path: path.Join("rootfs", rel), Mode: 0o644, Data: data,
		})
		return nil
	})
	if err != nil {
		return nil, err
	}
	return files, nil
}

// validateTmpfiles allows only the line types that create, remove or relabel a
// path. f, w, L and C write content; c, b and p create devices or FIFOs; e
// adjusts an existing path. None belongs in a reviewed static tree.
func validateTmpfiles(rel string, data []byte) error {
	safe := map[string]bool{"d": true, "D": true, "z": true, "Z": true, "v": true, "q": true, "Q": true}
	for number, line := range strings.Split(string(data), "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		fields := strings.Fields(line)
		if !safe[fields[0]] {
			return fmt.Errorf("system_files/%s:%d: tmpfiles type %q is not allowed", rel, number+1, fields[0])
		}
	}
	return nil
}

// validateDropin rejects the keys that turn a drop-in into a command or an
// environment override. ExecStart= is allowed because the reviewed fstrim
// drop-in has to replace the base unit's command; every other Exec* key is a
// new command and belongs in a package or a typed Plan field.
func validateDropin(rel string, data []byte) error {
	dangerous := map[string]bool{
		"Environment": true, "EnvironmentFile": true, "PassEnvironment": true,
		"StandardInput": true, "StandardOutput": true, "StandardError": true,
		"User": true, "Group": true, "RootDirectory": true, "WorkingDirectory": true,
		"LoadCredential": true, "SetCredential": true, "PAMName": true,
		"BindPaths": true, "BindReadOnlyPaths": true, "TemporaryFileSystem": true,
		"RootImage": true, "ExtensionImages": true,
	}
	for number, line := range strings.Split(string(data), "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") || strings.HasPrefix(line, "[") {
			continue
		}
		key, _, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		key = strings.TrimSpace(key)
		if key == "ExecStart" {
			continue
		}
		if strings.HasPrefix(key, "Exec") || strings.HasPrefix(key, "Environment") ||
			strings.Contains(key, "Command") || dangerous[key] {
			return fmt.Errorf("system_files/%s:%d: key %q is not allowed in a static drop-in", rel, number+1, key)
		}
	}
	return nil
}

// allowedSystemFile is the closed set the system_files tree may carry. A unit
// drop-in adjusts an existing unit; tmpfiles.d creates or relabels a path. A
// new .service, a .sh or a binary is a different mechanism and needs a
// reviewed Plan field, not this tree.
func allowedSystemFile(rel string) bool {
	if strings.Contains(rel, "..") {
		return false
	}
	if rest, ok := strings.CutPrefix(rel, "usr/lib/tmpfiles.d/"); ok {
		return strings.HasSuffix(rest, ".conf") && !strings.Contains(rest, "/")
	}
	if rest, ok := strings.CutPrefix(rel, "usr/lib/systemd/system/"); ok {
		parts := strings.Split(rest, "/")
		return len(parts) == 2 && strings.HasSuffix(parts[0], ".d") && strings.HasSuffix(parts[1], ".conf")
	}
	return false
}
