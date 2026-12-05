#!/usr/bin/env python3
"""Make GitHub releases from the AniBox zips pushed to this repository (see workflows/release.yml).

Every AniBox-<version>-windows.zip ever added to the checked-out history gets a release v<version>
(skipped when it exists), with the zip, "<zip>.sha256" and the notes latest.json had when that zip was
added. Then main gets latest.json pointing at the newest release's download, the README, and no zips
in its folder; the upload/* branches it handled are deleted afterwards, including ones an earlier run left
behind (GitHub keeps only one waiting run, so a dropped one is picked up by the next). Standard library + the gh command line.
"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

ZIP_RE = re.compile(r"^AniBox-(\d+(?:\.\d+){1,3})-windows\.zip$")
REPO = os.environ.get("GITHUB_REPOSITORY", "patschgoo/AniBox-release")
BRANCH = os.environ.get("GITHUB_REF_NAME", "main")


def run(*args, check=True, capture=True):
    r = subprocess.run(list(args), capture_output=capture, text=True)
    if check and r.returncode != 0:
        raise SystemExit(f"{' '.join(args[:3])} … failed: {(r.stderr or r.stdout or '').strip()[-500:]}")
    return r


def git(*args, check=True):
    return run("git", *args, check=check).stdout.strip()


def vkey(version):
    return tuple(int(x) for x in version.split("."))


def zips_in_history(ref="HEAD"):
    """{version: (commit that added the zip, file name)} for every zip added in ``ref``'s history."""
    out = {}
    log = git("log", "--no-renames", "--diff-filter=A", "--name-only", "--format=@%H", ref)  # a replaced zip looks like a rename otherwise
    commit = None
    for line in log.splitlines():
        if line.startswith("@"):
            commit = line[1:]
        elif line and "/" not in line:
            m = ZIP_RE.match(line)
            if m and m.group(1) not in out:  # newest first: the latest time it was added wins
                out[m.group(1)] = (commit, line)
    return out


def manifest_at(commit):
    try:
        return json.loads(git("show", f"{commit}:latest.json"))
    except (SystemExit, ValueError):
        return {}


def release_exists(tag):
    return run("gh", "release", "view", tag, "--repo", REPO, check=False).returncode == 0


def make_release(version, commit, name, target, latest, workdir, strict=False):
    """``strict`` (a zip on an upload branch): its latest.json must name it with the same SHA-256."""
    tag = "v" + version
    if release_exists(tag):
        print(f"{tag}: release already there")
        return
    zip_path = Path(workdir) / name
    with open(zip_path, "wb") as fh:  # bytes as they are (git show to a file, not through text)
        subprocess.run(["git", "show", f"{commit}:{name}"], stdout=fh, check=True)
    data = zip_path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    man = manifest_at(commit)
    if man.get("file") == name and man.get("sha256") and man["sha256"].lower() != sha:
        raise SystemExit(f"{name}: SHA-256 {sha} doesn't match latest.json ({man['sha256']}); no release made")
    if strict and (man.get("file") != name or not man.get("sha256")):
        # final review #32: a new upload is only released when its latest.json vouches for exactly this zip
        raise SystemExit(f"{name}: latest.json doesn't name this zip with its SHA-256; no release made")
    side = Path(workdir) / (name + ".sha256")
    side.write_text(f"{sha}  {name}\n", encoding="utf-8")
    notes = (man.get("notes") if man.get("file") == name else "") or f"AniBox {version}."
    body = Path(workdir) / f"notes-{version}.md"
    body.write_text(f"{notes}\n\n**First install:** download the zip below, right-click it → Properties → tick "
                    f"**Unblock**, unpack it anywhere and double-click `AniBox.bat`.\n"
                    f"**Update:** AniBox offers it by itself (Download, then Update now).\n\n"
                    f"SHA-256 of `{name}`: `{sha}` ({len(data):,} bytes)\n", encoding="utf-8")
    run("gh", "release", "create", tag, str(zip_path), str(side), "--repo", REPO, "--title", f"AniBox {version}",
        "--notes-file", str(body), "--target", target, "--latest" if latest else "--latest=false")
    print(f"{tag}: release made ({len(data):,} bytes)")


def realign_tags(ref="origin/main"):
    """A release tag whose commit isn't on main any more (main's history was rewritten) moves to the
    commit on main with the same files and the same subject; the release stays with its tag name."""
    commits = []
    for line in git("log", "--format=%H %T %s", ref).splitlines():
        sha, tree, subject = line.split(" ", 2) if line.count(" ") >= 2 else (line.split(" ") + ["", ""])[:3]
        commits.append((sha, tree, subject))
    for tag in git("tag", "--list", "v*").split():
        sha = git("rev-parse", tag + "^{commit}")
        if run("git", "merge-base", "--is-ancestor", sha, ref, check=False).returncode == 0:
            continue
        tree, subject = git("rev-parse", tag + "^{tree}"), git("log", "-1", "--format=%s", sha)
        match = next((c for c, tr, s in commits if tr == tree and s == subject), None)
        if not match:
            print(f"{tag}: its commit isn't on main and has no twin there; left as it is")
            continue
        git("push", "--force", "origin", f"{match}:refs/tags/{tag}")
        print(f"{tag}: moved to {match[:7]} on main")


def older_than_main(version):
    """True when main's latest.json already names a newer version (an older upload arrived late)."""
    try:
        on_main = json.loads(git("show", "origin/main:latest.json"))
    except (SystemExit, ValueError):
        return False
    return bool(on_main.get("version")) and vkey(version) < vkey(on_main["version"])


def has_file(ref, path):
    return run("git", "cat-file", "-e", f"{ref}:{path}", check=False).returncode == 0


def upload_branches():
    """Every upload/* branch on GitHub (final review #30: a run that was dropped from the queue leaves
    its branch behind; the next run of any branch picks it up)."""
    out = []
    for line in git("ls-remote", "--heads", "origin", "upload/*").splitlines():
        ref = line.split("\t", 1)[-1].strip()
        if ref.startswith("refs/heads/upload/"):
            out.append(ref[len("refs/heads/"):])
    return out


def main():
    head = git("rev-parse", "HEAD")
    git("fetch", "origin", "main")
    main_sha = git("rev-parse", "origin/main")
    realign_tags()
    # This run's own history, then every other upload branch still waiting (oldest version first).
    sources = [(BRANCH, head)]
    for br in upload_branches():
        if br == BRANCH:
            continue
        git("fetch", "origin", f"+refs/heads/{br}:refs/remotes/origin/{br}")
        sources.append((br, git("rev-parse", f"origin/{br}")))
    found, strict = {}, set()
    for br, ref in sources:
        for version, (commit, name) in zips_in_history(ref).items():
            found.setdefault(version, (commit, name))
            if br.startswith("upload/") and run("git", "merge-base", "--is-ancestor", commit, main_sha, check=False).returncode != 0:
                strict.add(version)
    if not found:
        print("No AniBox zips in the history: nothing to release.")
    on_main_now = manifest_at(main_sha)
    # the newest upload's latest.json (if newer than main's) becomes main's
    best = None
    for br, ref in sources:
        if not br.startswith("upload/"):
            continue
        m = manifest_at(ref)
        if m.get("version") and (best is None or vkey(m["version"]) > vkey(best[1]["version"])):
            best = (ref, m)
    newest = max(found, key=vkey) if found else None
    with tempfile.TemporaryDirectory() as work:
        for version in sorted(found, key=vkey):  # oldest first, so the newest ends up as "Latest"
            commit, name = found[version]
            make_release(version, commit, name, main_sha, version == newest and not older_than_main(version), work,
                         strict=version in strict)

    # main: latest.json pointing at the release, the README, and no zips in the folder
    git("checkout", "-q", "-B", "main", "origin/main")
    if best is not None and not (best[1]["version"] in found and release_exists("v" + best[1]["version"])):
        # B14: a latest.json whose zip wasn't released (or whose release failed) never reaches main
        print(f"The upload names {best[1]['version']}, but no zip for it was found and released: latest.json stays")
        best = None
    if best is not None:
        ref, m = best
        if on_main_now.get("version") and vkey(m["version"]) < vkey(on_main_now["version"]):
            print(f"The upload holds {m['version']}, older than main's {on_main_now['version']}: latest.json stays")
        else:
            git("checkout", ref, "--", "latest.json")
            if has_file(ref, "README.md"):  # final review #31: an upload without a README keeps main's
                git("checkout", ref, "--", "README.md")
    man = json.loads(Path("latest.json").read_text(encoding="utf-8")) if Path("latest.json").exists() else {}
    if man.get("file") and ZIP_RE.match(man["file"]):
        ver = ZIP_RE.match(man["file"]).group(1)
        man["url"] = f"https://github.com/{REPO}/releases/download/v{ver}/{man['file']}"
        Path("latest.json").write_text(json.dumps(man, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for p in Path(".").iterdir():
        if ZIP_RE.match(p.name):
            git("rm", "-q", "--", p.name)
    git("add", "--", *[f for f in ("latest.json", "README.md") if Path(f).exists()])
    if git("diff", "--cached", "--name-only"):  # only what this script staged
        git("commit", "-q", "-m", f"AniBox {man.get('version', '')}: download from the GitHub release")
        git("push", "origin", "main")
        print("main updated: latest.json points at the release; no zips in the folder")
    else:
        print("main already up to date")
    # GitHub's "Latest" follows main's latest.json, so an older upload (made after a newer one) never takes it
    if man.get("version") and release_exists("v" + man["version"]):
        run("gh", "release", "edit", "v" + man["version"], "--repo", REPO, "--latest")
        print(f"v{man['version']} is the Latest release")
    for br, _ in sources:
        if br.startswith("upload/"):
            if run("git", "push", "origin", "--delete", br, check=False).returncode == 0:
                print(f"{br} deleted")
            else:
                print(f"{br}: already gone")


if __name__ == "__main__":
    main()
