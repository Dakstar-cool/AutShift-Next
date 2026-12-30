# SPDX-License-Identifier: Apache-2.0
"""Local, detached Git candidates for trusted projects. Never clean up user files."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from io import BytesIO
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from types import MappingProxyType

import sources


_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_UNSAFE = re.compile(r'[\x00-\x1f\x7f\ud800-\udfff\\:*?"<>|\[\]{}]')
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I)


_MANIFESTS = ContextVar("cycle_manifests", default=None)


@contextmanager
def inspection_scope():
    """Limit reuse to one synchronous edit cycle, including its joint checks."""
    manifests = _MANIFESTS.set({})
    inspection = sources._INSPECTIONS.set({})
    try:
        yield
    finally:
        sources._INSPECTIONS.reset(inspection)
        _MANIFESTS.reset(manifests)


def _safe(operation):
    @wraps(operation)
    def checked(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except (OSError, RuntimeError, UnicodeError, subprocess.SubprocessError):
            raise ValueError("local Git operation unavailable or timed out") from None
    return checked


def validate_paths(paths: list[str]) -> list[str]:
    """Return a copy of the exact file allowlist, rejecting ambiguous spellings."""
    if not isinstance(paths, list) or not paths:
        raise ValueError("expected a nonempty file list")
    seen = set()
    for path in paths:
        if not isinstance(path, str) or _UNSAFE.search(path) or path.startswith("-"):
            raise ValueError("expected an exact relative file path")
        for part in path.split("/"):
            if (not part or part != part.strip() or part.endswith(".")
                    or part.casefold() in (".git", ".gitmodules")
                    or re.fullmatch(r"git~[0-9]+", part, re.I)
                    or _DEVICE.fullmatch(part.split(".", 1)[0].rstrip())):
                raise ValueError("unsafe path component")
        if path.casefold() in seen:
            raise ValueError("duplicate or ambiguous file path")
        seen.add(path.casefold())
    return paths.copy()


def _git(directory, *args, data=b"", missing=False, probe=False):
    git = sources.git_executable()
    if not git:
        raise ValueError("Git unavailable")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_LITERAL_PATHSPECS="1",
               GIT_AUTHOR_NAME="AutShift", GIT_COMMITTER_NAME="AutShift",
               GIT_AUTHOR_EMAIL="autshift@noreply.invalid", GIT_COMMITTER_EMAIL="autshift@noreply.invalid")
    if probe:
        env.update(LC_ALL="C", LANGUAGE="C")
    cmd = [os.path.abspath(git), "-C", str(directory), "-c", "core.hooksPath=" + os.devnull,
           "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "gc.auto=0",
           "-c", "commit.gpgSign=false", "-c", "rerere.enabled=false", "-c", "submodule.recurse=false"]
    result = subprocess.run([*cmd, *args], input=data, capture_output=True, env=env, timeout=60,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if probe:
        return result
    if missing and result.returncode == 1 and not result.stderr and not result.stdout:
        return None
    if result.returncode:
        raise ValueError("Git operation failed or conflicted, inspect the local worktree")
    return result.stdout


def _oid(value):
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise ValueError("expected a full Git object ID")
    return value


def _id_at(directory, *args):
    return _oid(_git(directory, *args).strip().decode("ascii"))


def _plain(path):
    """Refuse path redirection, including Windows junctions."""
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("unsafe worktree location")
    # macOS temp roots can use these system aliases. Only expand the known
    # top-level link to its expected target. Still reject links in the project.
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        alias = Path("/", path.parts[1])
        destination = Path("/private", path.parts[1])
        if alias.resolve(strict=True) == destination:
            path = destination / path.relative_to(alias)
    for entry in (*reversed(path.parents), path):
        if entry.is_symlink() or entry.is_junction():
            raise ValueError("linked filesystem paths are unsupported")
    # Git writes long paths into the worktree metadata even if TEMP uses
    # Windows 8.3 aliases. Expand them only after checking every component.
    return path.resolve(strict=False) if os.name == "nt" else path


def _check_config(root):
    if _git(root, "config", "--name-only", "--get-regexp",
            sources.WORKTREE_DRIVERS, missing=True):
        raise ValueError("external Git filters or merge drivers are unsupported")


def _matches_files(root, files, directories):
    """Match the whole plain checkout to Git's tree. Never open extra files."""
    import hashlib

    pending = [root]
    budget = 1 << 20
    seen = 0
    while pending:
        parent = pending.pop()
        with os.scandir(parent) as entries:
            for entry in entries:
                if parent == root and entry.name == ".git":
                    continue
                path = Path(entry.path)
                name = path.relative_to(root).as_posix()
                # DirEntry.stat reports a zero link count on Windows.
                info = path.lstat()
                if (entry.name.casefold() in (".git", ".gitattributes", ".gitmodules")
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    return False
                if stat.S_ISDIR(info.st_mode):
                    if name not in directories:
                        return False
                    pending.append(path)
                    continue
                if (name not in files or not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1 or info.st_size > budget):
                    return False
                mode, oid = files[name]
                if (mode == b"100755") != bool(info.st_mode & stat.S_IXUSR):
                    return False
                data = sources._small_file(path, info.st_size)
                if data is None or len(data) != info.st_size:
                    return False
                digest = hashlib.sha1(b"blob %d\0" % len(data), usedforsecurity=False)
                digest.update(data)
                if digest.hexdigest().encode("ascii") != oid:
                    return False
                budget -= len(data)
                seen += 1
    return seen == len(files)


def _small_source(root):
    """Revalidate a previously clean main checkout against its immutable Git manifest."""
    cache = sources._INSPECTIONS.get()
    saved = cache and cache.get("source")
    if not saved or saved[0] != root:
        return None
    _, inputs, index = saved
    snapshot, revision = inputs[:2]
    common = root / ".git"
    files = _MANIFESTS.get().get((root, revision))
    directories = cache.get("directories", {}).get((root, revision))
    if (files is None or directories is None or len(files) > 128 or len(directories) > 32
            or b"attributesfile" in snapshot[1].lower()):
        return None

    def current():
        return (sources._config_snapshot(root) == snapshot and sources._index_bytes(common) == index
                and sources._head_inputs(snapshot, revision) == inputs)

    try:
        # No inspection shortcut on redirected or missing repository metadata.
        for directory in (common, common / "refs", common / "objects"):
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return None
        for marker in ("info/attributes", "objects/info/alternates"):
            try:
                (common / marker).lstat()
            except FileNotFoundError:
                continue
            return None
        if not current():
            return None
        commit = _loose_object(common, revision, b"commit")
        if commit is None:
            return None
        tree, _ = _commit_fields(commit)
        for oid in (tree, *directories.values()):
            if _loose_object(common, oid, b"tree") is None:
                return None
        if not _matches_files(root, files, directories):
            return None
    except (OSError, RuntimeError):
        return None
    if not current():
        raise ValueError("Git HEAD, index or configuration changed during inspection")
    return revision


@_safe
def base(repo: Path) -> str:
    root = _plain(repo)
    return _small_source(root) or sources.git_candidate(root, for_edit=True)


def _source(repo, revision, *, full=False):
    root = _plain(repo)
    if _oid(revision) != (sources.git_candidate(root, for_edit=True) if full else base(root)):
        raise ValueError("source revision has changed")
    return root


@_safe
def confirm_descendant(repo: Path, ancestor: str, revision: str) -> str:
    """Prove ancestry of a fresh candidate before accepting new evidence for a dependency."""
    root = _plain(repo)
    _git(root, "merge-base", "--is-ancestor", _oid(ancestor), _oid(revision))
    _source(root, revision)
    return ancestor


def _linked(root, target, revision, *, clean=False, prefetch=None):
    """Check both directions of the linked worktree's administrative record."""
    target = _plain(target)
    pointer = _plain(target / ".git")
    if not pointer.is_file() or pointer.stat().st_size > 32768:
        raise ValueError("expected a linked worktree")
    link = pointer.read_text(encoding="utf-8").rstrip("\r\n")
    if not link.startswith("gitdir: "):
        raise ValueError("invalid worktree metadata")
    admin = _plain(target / link[8:])
    # For a normal main checkout the directory itself is the common directory.
    # Ask Git for linked sources and layouts which explicitly redirect it.
    # Recompute on each observation, never trust an earlier checkout identity.
    common_dir = _plain(root / ".git")
    if not common_dir.is_dir() or os.path.lexists(common_dir / "commondir"):
        common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\r\n")
        common_dir = _plain(common.decode("utf-8"))
    if admin.parent != common_dir / "worktrees":
        raise ValueError("worktree belongs to another repository")
    backlink = _plain(admin / "gitdir")
    back = backlink.read_text(encoding="utf-8").rstrip("\r\n")
    if _plain(admin / back) != pointer:
        raise ValueError("worktree back-pointer mismatch")
    if clean or sources.known_detached(target, common_dir, admin, revision):
        # The clean path always asks Git. A dirty worker may reuse only the
        # detached identity checked at creation, with fresh HEAD and pointers.
        if clean and prefetch is not None:
            _prefetch_checkout(target, admin, prefetch)
        if clean and sources.git_candidate(target, for_edit=True, linked=(common_dir, admin)) != revision:
            raise ValueError("expected the original detached worktree and revision")
        if (_plain(pointer).read_text(encoding="utf-8").rstrip("\r\n") != link
                or _plain(backlink).read_text(encoding="utf-8").rstrip("\r\n") != back):
            raise ValueError("expected the original detached worktree and revision")
        return
    # --symbolic-full-name prints HEAD itself only in the detached case.
    actual = _git(target, "rev-parse", "--path-format=absolute", "--git-common-dir",
                  "--absolute-git-dir", "--show-toplevel", "HEAD^{commit}", "--symbolic-full-name", "HEAD"
                  ).decode("utf-8").splitlines()
    if (len(actual) != 5 or _plain(actual[0]) != common_dir or _plain(actual[1]) != admin
            or _plain(actual[2]) != target or actual[3:] != [revision, "HEAD"]):
        raise ValueError("expected the original detached worktree and revision")


def _manifest(root, tree=None):
    """Compare exact modes, paths and objects, including special index flags."""
    # Full content IDs only. Never cache the live index manifest.
    cache = _MANIFESTS.get() if tree else None
    if tree is not None:
        _oid(tree)
    if cache is not None and (root, tree) in cache:
        return cache[root, tree]
    # Only the main source needs directory IDs to verify tree availability.
    state = sources._INSPECTIONS.get()
    saved = state and state.get("source")
    include_dirs = bool(cache is not None and saved and saved[0] == root and saved[1][1] == tree)
    output = (_git(root, "ls-tree", "-rt" if include_dirs else "-r", "-z", tree, "--") if tree else
              _git(root, "ls-files", "-v", "--stage", "-z"))
    files, directories = {}, {}
    for row in output.split(b"\0"):
        if not row:
            continue
        meta, name = row.split(b"\t", 1)
        if tree:
            mode, kind, oid = meta.split()
            if mode == b"040000" and kind == b"tree":
                directories[name.decode("utf-8")] = _oid(oid.decode("ascii"))
                continue
        else:
            tag, mode, oid, stage = meta.split()
            if (tag, stage) != (b"H", b"0"):
                raise ValueError("unsupported index flags or unresolved conflicts")
        if mode not in (b"100644", b"100755"):
            raise ValueError("symlinks and gitlinks are unsupported")
        files[name.decode("utf-8")] = (mode, oid)
    if cache is not None and len(cache) < 3 and len(output) <= 4 << 20:
        cache[root, tree] = files = MappingProxyType(files)
        if include_dirs:
            state.setdefault("directories", {})[root, tree] = directories
    return files


def _check_entry(info):
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("unsafe worktree entry")


def _walk_files(target):
    # Include ignored paths and embedded repositories which status can omit.
    # Check every directory in the caller before descending, even when the
    # leaf file checks below are batched.
    stack = [(os.fspath(target), "")]
    while stack:
        directory, prefix = stack.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if not prefix and entry.name == ".git":
                    continue
                if entry.name.casefold() == ".git":
                    raise ValueError("unsafe worktree entry")
                if entry.is_dir(follow_symlinks=False):
                    info = os.lstat(entry.path)
                    _check_entry(info)
                    if not stat.S_ISDIR(info.st_mode):
                        raise ValueError("worktree directory changed")
                    stack.append((entry.path, prefix + entry.name + "/"))
                else:
                    yield entry.path, prefix + entry.name


def _checked_name(entry):
    path, name = entry
    # Windows DirEntry.stat does not supply the actual hard-link count.
    info = os.lstat(path)
    _check_entry(info)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("expected regular, unlinked files")
    return name


def _check_files(batch):
    return [_checked_name(entry) for entry in batch]


def _files(target, *, workers=1):
    if workers == 1:
        yield from map(_checked_name, _walk_files(target))
        return

    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    from itertools import batched

    # Limit outstanding paths even if an untrusted worker added many files.
    # Resolve each batch before exposing its names. Fail before Git diff/add.
    pending = deque()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for batch in batched(_walk_files(target), 64):
            pending.append(pool.submit(_check_files, batch))
            if len(pending) >= workers * 2:
                yield from pending.popleft().result()
        while pending:
            yield from pending.popleft().result()


def _changes(before, after):
    return {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


@_safe
def create(repo: Path, target: Path, revision: str) -> None:
    root = _source(repo, revision)
    files = _manifest(root, revision)
    _checkout(root, _plain(target), revision, files)


def _checkout_options(root, file_count=0):
    """Parallelize large checkouts without overriding an existing local policy."""
    cache = sources._INSPECTIONS.get()
    if not cache or "verified" not in cache:
        return ()
    snapshot = sources._config_snapshot(root)
    if not snapshot or cache["verified"] != snapshot[:2] or b"checkout" in snapshot[1].lower():
        return ()
    # Git itself knows how many entries have to be populated. Small trees
    # stay sequential even when the host can support parallel checkouts.
    cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    limit = 8 if sys.platform == "win32" and file_count >= 4096 else 4
    workers = min(limit, cpus)
    if workers < 2:
        return ()
    return ("-c", f"checkout.workers={workers}", "-c", "checkout.thresholdForParallelism=1024")


def _read_prefix(path):
    """Warm a small regular file without following links or retaining its data."""
    try:
        info = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536
                or getattr(info, "st_file_attributes", 0) & (
                    stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE)):
            return
        with open(path, "rb", buffering=0) as stream:
            stream.read(4096)
    except OSError:
        pass  # The subsequent Git status is authoritative.


def _prefetch_checkout(target, admin, files):
    """Overlap cold reads for Git's racy timestamps on a fresh parallel checkout."""
    if sys.platform != "win32" or len(files) < 1024 or target.drive.startswith("\\"):
        return
    try:
        # Only use names from a verified Git tree. Index timestamps are hints
        # for scheduling reads, never evidence of identical file contents.
        stamp = (admin / "index").stat().st_mtime_ns // 1_000_000_000
        mtimes = {}
        if sources._plain_index(sources._index_bytes(admin), mtimes=mtimes) != files:
            return
        names = [name for name, mtime in mtimes.items() if mtime >= stamp][:4096]
        if len(names) < 64:
            return
        validate_paths(names)
        parents = {target}
        paths = []
        for name in names:
            parent = target
            *directories, leaf = name.split("/")
            for part in directories:
                parent = parent / part
                if parent not in parents:
                    info = parent.lstat()
                    if (not stat.S_ISDIR(info.st_mode)
                            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        return
                    parents.add(parent)
            paths.append(os.fspath(parent / leaf))

        from concurrent.futures import ThreadPoolExecutor

        workers = min(8, getattr(os, "process_cpu_count", os.cpu_count)() or 1)
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for _ in pool.map(_read_prefix, paths):
                    pass
    except (OSError, RuntimeError, ValueError):
        # A failed hint cannot approve a checkout or bypass Git's checks.
        return


def _checkout(root, target, revision, files=None):
    """Create the detached checkout after validating the source and its immutable tree."""
    if target.is_relative_to(root) or os.path.lexists(target):
        raise ValueError("expected a new worktree outside the source checkout")
    target.mkdir(parents=True, exist_ok=False)
    options = _checkout_options(root, len(files) if files else 0)
    _git(root, *options, "worktree", "add", "--quiet", "--detach", "--", str(target), revision)
    _linked(root, target, revision, clean=True, prefetch=files if options else None)


def _commit(root, target, revision, before, allowed, message):
    tree = _id_at(target, "write-tree")
    # The new object must be reachable through the source repository, too.
    changed = _changes(before, _manifest(root, tree))
    if not changed or not changed <= allowed:
        raise ValueError("empty or out-of-scope change")
    commit = _id_at(target, "commit-tree", tree, "-p", revision, "-m", message)
    _linked(root, target, revision)
    _git(target, "update-ref", "--no-deref", "HEAD", commit, revision)
    if base(target) != commit or base(root) != revision:
        raise ValueError("candidate or source changed during commit")
    return {"commit": commit, "files": sorted(changed)}


def _worker_index(target):
    """Use a fresh index only for a linked checkout proven in this cycle."""
    cache = sources._INSPECTIONS.get()
    saved = cache and cache.get("detached", {}).get(target)
    if saved and sources._config_snapshot(target) == saved[0]:
        admin = saved[0][2]
        data = sources._index_bytes(admin)
        files = sources._plain_index(data)
        if files is not None:
            if sources._config_snapshot(target) != saved[0] or sources._index_bytes(admin) != data:
                raise ValueError("Git index or configuration changed during inspection")
            return files
    return _manifest(target)


def _snapshot_options(target, before):
    """Allow Git for Windows to query directory metadata within one diff or add."""
    if sys.platform == "win32" and len(before) > 128:
        cache = sources._INSPECTIONS.get()
        saved = cache and cache.get("detached", {}).get(target)
        if (saved and b"fscache" not in saved[0][1].lower()
                and sources._config_snapshot(target) == saved[0]):
            return ("-c", "core.fscache=true")
    return ()


def _unstaged(target, revision, before):
    if _worker_index(target) != before:
        raise ValueError("worker changed the Git index")
    workers = 1
    if sys.platform == "win32" and len(before) >= 1024:
        workers = min(4, getattr(os, "process_cpu_count", os.cpu_count)() or 1)
    changed = set(_files(target, workers=workers)) ^ before.keys()
    diff = _git(target, *_snapshot_options(target, before), "diff", "--no-ext-diff", "--no-textconv",
                "--no-renames", "--name-only", "-z", revision, "--")
    changed.update(name.decode("utf-8") for name in diff.split(b"\0") if name)
    return changed


@_safe
def snapshot(repo: Path, target: Path, revision: str, paths: list[str]) -> dict:
    allowed = set(validate_paths(paths))
    root, target = _source(repo, revision), _plain(target)
    _linked(root, target, revision)
    before = _manifest(root, revision)
    changed = _unstaged(target, revision, before)
    if not changed or not changed <= allowed:
        raise ValueError("empty or out-of-scope worker result")
    payload = b"".join(name.encode("utf-8") + b"\0" for name in sorted(changed))
    _git(target, *_snapshot_options(target, before), "add", "-A", "--pathspec-from-file=-",
         "--pathspec-file-nul", data=payload)
    return _commit(root, target, revision, before, changed, "AutShift worker snapshot")


def _loose_object(common, oid, kind):
    """Verify one small object. Caller must establish the repository layout."""
    if kind not in (b"commit", b"tree") or len(_oid(oid)) != 40:
        return None
    # Never retain an object across calls. A repack or larger object should
    # use Git's normal object database lookup.
    limit = 65536
    obj = common / "objects" / oid[:2] / oid[2:]
    try:
        import hashlib
        import zlib

        if obj.resolve(strict=True) != obj or obj.lstat().st_nlink != 1:
            return None
        compressed = sources._small_file(obj, limit)
    except (ImportError, OSError, RuntimeError, ValueError):
        return None
    if compressed is None:
        return None
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(compressed, limit + 1)
    except zlib.error:
        raise ValueError("invalid loose Git object") from None
    if len(raw) > limit:
        return None
    header, separator, body = raw.partition(b"\0")
    if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or not separator or header != b"%s %d" % (kind, len(body))
            or hashlib.sha1(raw, usedforsecurity=False).hexdigest() != oid):
        raise ValueError("invalid loose Git object identity")
    return body


def _loose_commit(root, oid):
    """Read one local commit in a verified files-backend checkout."""
    cache = sources._INSPECTIONS.get()
    if not cache or "verified" not in cache:
        return None
    common = root / ".git"
    snapshot = sources._config_snapshot(root)
    if snapshot != (*cache["verified"], common):
        return None
    try:
        head = sources._small_file(common / "HEAD", 256)
        if (not re.fullmatch(rb"(?:ref: refs/heads/[a-zA-Z0-9_-]{1,128}|[0-9a-f]{40})\n", head or b"")
                or not (common / "refs").is_dir()):
            return None
    except OSError:
        return None
    body = _loose_object(common, oid.decode("ascii"), b"commit")
    return body if sources._config_snapshot(root) == snapshot else None


def _commit_fields(body):
    if not body.startswith(b"tree "):
        raise ValueError("invalid commit object")
    fields = body.partition(b"\n\n")[0].split(b"\n")
    tree = _oid(fields[0][5:].decode("ascii"))
    return tree, [line[7:] for line in fields if line.startswith(b"parent ")]


def _commit_info(root, commits):
    """Batch raw immutable objects, without history rewriting by shallow boundaries or grafts."""
    oids = [_oid(commit).encode("ascii") for commit in commits]
    if len(oids) == 1:
        body = _loose_commit(root, oids[0])
        if body is not None:
            return [_commit_fields(body)]
    stream = BytesIO(_git(root, "cat-file", "--batch", data=b"\n".join(oids) + b"\n"))
    result = []
    for oid in oids:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"commit"] or not header[2].isdigit():
            raise ValueError("expected an existing commit object")
        # A message can contain arbitrary newlines and apparent object headers.
        size = int(header[2])
        body = stream.read(size)
        if len(body) != size or stream.read(1) != b"\n":
            raise ValueError("invalid commit object")
        result.append(_commit_fields(body))
    if stream.read(1):
        raise ValueError("unexpected additional Git object")
    return result


def _direct_children(root, revision, commits):
    expected = [_oid(revision).encode("ascii")]
    info = _commit_info(root, commits)
    if any(parents != expected for _, parents in info):
        raise ValueError("candidate must have only the expected base parent")
    return [tree for tree, _ in info]


@_safe
def same_tree(repo: Path, left: str, right: str) -> bool:
    """Compare two complete commit trees, ignoring messages, timestamps and parents."""
    root = _plain(repo)
    first, second = _commit_info(root, [left, right])
    return first[0] == second[0]


@_safe
def create_repair(repo: Path, target: Path, revision: str, commit: str, paths: list[str]) -> None:
    """Materialize a failed snapshot as unstaged edits on a new detached base."""
    allowed = set(validate_paths(paths))
    root, target = _source(repo, revision), _plain(target)
    if (target.is_relative_to(root) or os.path.lexists(target)
            or any(os.path.lexists(parent / ".git") for parent in target.parents)):
        raise ValueError("expected a new repair directory outside existing checkouts")
    _direct_children(root, revision, [commit])
    before, saved = _manifest(root, revision), _manifest(root, commit)
    changed = _changes(before, saved)
    if not changed or not changed <= allowed:
        raise ValueError("empty or out-of-scope repair snapshot")

    # Never copy files from the failed worker. Populate only a new, empty worktree,
    # without force or deletion. HEAD remains on the original revision throughout.
    target.mkdir(parents=True, exist_ok=False)
    _git(root, "worktree", "add", "--quiet", "--detach", "--no-checkout", "--", str(target), revision)
    _linked(root, target, revision)
    _check_config(target)
    if any(entry.name != ".git" for entry in target.iterdir()):
        raise ValueError("repair directory is no longer empty")
    _git(target, "read-tree", commit)
    if _manifest(target) != saved:
        raise ValueError("repair index differs from the snapshot")
    _git(target, "checkout-index", "--all")
    if set(_files(target)) != saved.keys():
        raise ValueError("repair files differ from the snapshot")
    _git(target, "diff", "--quiet", "--no-ext-diff", "--no-textconv", "--")
    # read-tree without -u changes only this worktree's index. Additions become
    # untracked and removed files remain absent for the next snapshot.
    _linked(root, target, revision)
    _git(target, "read-tree", revision)
    if _unstaged(target, revision, before) != changed:
        raise ValueError("repair did not reproduce the expected unstaged paths")
    _source(root, revision)
    _linked(root, target, revision)


@_safe
def verify_saved(repo: Path, target: Path, revision: str, commit: str) -> None:
    """Revalidate an idle snapshot before the first approved check can use it."""
    root, target = _source(repo, revision), _plain(target)
    _direct_children(root, revision, [commit])
    _linked(root, target, commit, clean=True)
    if set(_files(target)) != _manifest(target, commit).keys():
        raise ValueError("saved worktree changed while checks were queued")


@_safe
def integrate(repo: Path, target: Path, revision: str, commits: list[str], *, reserved=False) -> str:
    if not isinstance(commits, list) or not commits:
        raise ValueError("expected distinct worker commits")
    ordered = tuple(_oid(c) for c in commits)
    if len(set(ordered)) != len(ordered):
        raise ValueError("expected distinct worker commits")
    # The coordinator already verified the live base when reserving this
    # integration. Only read immutable objects until the pre-checkout barrier.
    root = _plain(repo) if reserved else _source(repo, revision)
    target = _plain(target)
    _oid(revision)
    before, allowed = _manifest(root, revision), set()
    trees = _direct_children(root, revision, ordered)
    for tree in trees:
        after = _manifest(root, tree)
        changed = _changes(before, after)
        allowed.update(validate_paths(sorted(changed)))
    # Revalidate the live checkout immediately before worktree creation. Only
    # the manifest of the exact source object can be reused across Git calls.
    _source(root, revision)
    message = "AutShift integrated candidate"
    if len(ordered) == 1:
        # A direct child's validated tree is already the complete result. Check
        # it out under the integration commit so checks still run in a new tree.
        if target.is_relative_to(root) or os.path.lexists(target):
            raise ValueError("expected a new worktree outside the source checkout")
        candidate = _id_at(root, "commit-tree", trees[0], "-p", revision, "-m", message)
        _checkout(root, _plain(target), candidate, after)
        _source(root, revision)
        return candidate
    _checkout(root, _plain(target), revision, before)
    _git(target, "cherry-pick", "--no-commit", "--no-gpg-sign", "--no-walk=unsorted", *ordered)
    return _commit(root, target, revision, before, allowed, message)["commit"]


def _ref(branch):
    if not isinstance(branch, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", branch):
        raise ValueError("invalid AutShift branch name")
    return "refs/heads/autshift/" + branch


_EMPTY_PACKED_REFS = b"# pack-refs with: peeled fully-peeled sorted \n"


def _loose_branch_missing(path):
    # Look up the exact spelling on disk so a case-insensitive filesystem
    # also finds aliases. A dangling symlink is an entry, not a free name.
    try:
        parent = path.parent.lstat()
    except FileNotFoundError:
        return True
    if (not stat.S_ISDIR(parent.st_mode)
            or getattr(parent, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return False
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _branch_absent(root, ref):
    """Prove absence only in a freshly verified, plain files-backend checkout."""
    cache = sources._INSPECTIONS.get()
    common = root / ".git"
    if not cache or "verified" not in cache:
        return False
    snapshot = sources._config_snapshot(root)
    if snapshot != (*cache["verified"], common):
        return False
    try:
        for directory in (common, common / "objects", common / "refs", common / "refs/heads"):
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return False
        head = sources._small_file(common / "HEAD", 256)
        if not re.fullmatch(rb"(?:ref: refs/heads/[a-zA-Z0-9_-]{1,128}|[0-9a-f]{40})\n", head or b""):
            return False
        if not _loose_branch_missing(common / ref):
            return False
        # A normal clone can contain just Git's empty packed-refs header.
        # Never interpret packed names or treat a read error as absence.
        packed = common / "packed-refs"
        try:
            info = packed.lstat()
        except FileNotFoundError:
            pass
        else:
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or sources._small_file(packed, len(_EMPTY_PACKED_REFS)) != _EMPTY_PACKED_REFS):
                return False
        return sources._config_snapshot(root) == snapshot and _loose_branch_missing(common / ref)
    except (OSError, RuntimeError, ValueError):
        return False


@_safe
def branch_exists(repo: Path, branch: str) -> bool:
    """Test name occupancy without resolving symbolic refs or peeling objects."""
    root, ref = _plain(repo), _ref(branch)
    if _branch_absent(root, ref):
        return False
    result = _git(root, "show-ref", "--exists", ref, probe=True)
    if result.returncode == 129:
        # Older Git lacks --exists. A dangling symref or a missing object
        # still occupies the name. Never use the peeled commit as this test.
        return (_git(root, "symbolic-ref", "--quiet", ref, missing=True) is not None
                or _git(root, "rev-parse", "--quiet", "--verify", ref, missing=True) is not None)
    if result.returncode == 0:
        return True
    if (result.returncode == 2 and not result.stdout
            and result.stderr.rstrip(b"\r\n") in (b"", b"error: reference does not exist")):
        return False
    raise ValueError("cannot verify integration branch availability")


@_safe
def branch_head(repo: Path, branch: str) -> str | None:
    root, ref = _plain(repo), _ref(branch)
    if _git(root, "symbolic-ref", "--quiet", ref, missing=True) is not None:
        raise ValueError("symbolic branch references are unsupported")
    value = _git(root, "rev-parse", "--quiet", "--verify", ref + "^{commit}", missing=True)
    return None if value is None else _oid(value.strip().decode("ascii"))


@_safe
def publish(repo: Path, target: Path, revision: str, commit: str, branch: str) -> str:
    ref = _ref(branch)
    # Always do a full Git inspection of the source before publication.
    root = _source(repo, revision, full=True)
    _linked(root, target, _oid(commit))
    _direct_children(root, revision, [commit])
    if branch_exists(root, branch):
        raise ValueError("integration branch already exists")
    # Git accepts worktrees/<id>/HEAD for reads but not as a transaction ref.
    # Recheck the detached candidate, then verify the source HEAD and create a
    # missing branch together. The checked-out files themselves are not locked.
    _linked(root, target, commit, clean=True)
    commands = f"verify HEAD\0{revision}\0option no-deref\0create {ref}\0{commit}\0"
    _git(root, "update-ref", "--stdin", "-z", data=commands.encode("utf-8"))
    return ref
