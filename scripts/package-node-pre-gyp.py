import argparse
import base64
import gzip
import hashlib
import io
import json
import stat
import tarfile
from pathlib import Path, PurePosixPath


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integrity(data):
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def archive_files(data):
    require(len(data) <= 4 * 1024 * 1024, "Compressed archive exceeds its bound")
    files = {}
    seen = set()
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            name = member.name
            require(name not in seen, "Duplicate archive member")
            seen.add(name)
            require((name.startswith("package/") or (name == "package" and member.isdir())) and not PurePosixPath(name).is_absolute() and not any(part in {"", ".", ".."} for part in name.rstrip("/").split("/")), "Archive member must remain inside package")
            require(member.isfile() or member.isdir(), "Only regular files and directories are accepted")
            if member.isdir():
                continue
            total += member.size
            require(total <= 8 * 1024 * 1024, "Archive payload exceeds its bound")
            files[name] = archive.extractfile(member).read()
    require({"package/package.json", "package/LICENSE"} <= files.keys(), "Required package metadata or license is missing")
    return files


def pack_files(files, executable_paths=("package/out/cli.js",)):
    payload = io.BytesIO()
    directories = {str(parent) for name in files for parent in PurePosixPath(name).parents if str(parent) != "."}
    with tarfile.open(fileobj=payload, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name in sorted(directories):
            member = tarfile.TarInfo(name)
            member.type = tarfile.DIRTYPE
            member.mode = 0o755
            archive.addfile(member)
        for name, data in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o755 if name in executable_paths else 0o644
            archive.addfile(member, io.BytesIO(data))
    output = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=output, compresslevel=9, mtime=0) as compressed:
        compressed.write(payload.getvalue())
    return output.getvalue()


def replace_once(source, before, after):
    require(source.count(before) == 1, "Changed upstream integration anchor requires review")
    return source.replace(before, after)


def verify_installed(directory, files):
    require(not directory.is_symlink(), "Installed provider must remain local")
    for name, data in files.items():
        filename = directory / name.removeprefix("package/")
        require(stat.S_ISREG(filename.lstat().st_mode) and filename.read_bytes() == data, "Installed package bytes mismatch: " + name)



ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "vendor/node-pre-gyp"
GRAPH_ROOTS = (".",)


def replace_block(source, start, end, replacement):
    require(source.count(start) == 1, "Changed upstream block start requires review")
    first = source.index(start)
    last = source.index(end, first + len(start))
    return source[:first] + replacement + source[last:]


def patch_install(source):
    source = replace_block(
        source,
        "\n      let extractions = 0;",
        "    });\n  } catch",
        """
      extract({ input: dataStream }, targetDir).then((count) => {
        log.info('install', `extracted file count: ${count}`);
        callback();
      }, callback);
""",
    )
    source = replace_block(
        source,
        "      const dataStream = res.body;",
        "    })\n    .then((text)",
        """      return extract({ input: res.body }, targetDir).then((count) => `extracted file count: ${count}`);
""",
    )
    return replace_block(
        source,
        "function extract(to, onentry)",
        "function do_build",
        """function extract(source, targetDir) {
  let count = 0;
  return tar.extract({
    ...source,
    cwd: targetDir,
    strip: 1,
    onEntry(entry) {
      count += 1;
      log.info('install', `unpacking ${entry.path}`);
    }
  }).then(() => count);
}

function extract_from_local(from, targetDir, callback) {
  if (!fs.existsSync(from)) {
    return callback(new Error('Cannot find file ' + from));
  }
  log.info('Found local file to extract from ' + from);

  return extract({ file: from }, targetDir).then((count) => {
    if (count === 0) {
      return callback(new Error('There was a fatal problem while extracting the tarball'));
    }
    log.info('tarball', 'done parsing tarball');
    callback();
  }, callback);
}

""",
    )


def patch_package(source):
    source = replace_once(source, "      tar.create({", "      return tar.create({")
    return replace_block(
        source,
        "      }, files, (err2) => {",
        "  });\n}",
        """      }, files);
    }).then(() => {
      log.info('package', 'Binary staged at "' + tarball + '"');
      callback();
    }, callback);
""",
    )


def build(record):
    data = (SOURCE / "upstream" / record["archive"]).read_bytes()
    require(integrity(data) == record["integrity"], "Original archive integrity mismatch")
    files = archive_files(data)
    original = files["package/package.json"]
    metadata = json.loads(original)
    require(all(metadata[key] == record[key] for key in ("name", "version", "license")), "Original package identity mismatch")
    require(metadata["dependencies"]["tar"] == "^7.4.0", "Review changes to the parent tar contract")
    metadata["version"] = record["patchedVersion"]
    metadata["private"] = True
    metadata["engines"]["node"] = ">=22"
    metadata["dependencies"]["tar"] = record["tar"]
    files["package/package.json"] = (json.dumps(metadata, indent=2) + "\n").encode()
    for name, patch in (("install.js", patch_install), ("package.js", patch_package)):
        location = "package/lib/" + name
        files[location] = patch(files[location].decode()).encode()
    require("package/WEBOPS-COMPAT.json" not in files, "Reserved provenance member already exists")
    files["package/WEBOPS-COMPAT.json"] = (json.dumps(record, indent=2) + "\n").encode()
    return pack_files(files, executable_paths=("package/bin/node-pre-gyp",))


def check(target, data, record):
    require(stat.S_ISREG(target.lstat().st_mode) and target.read_bytes() == data, "Maintained archive does not reproduce")
    for prefix in GRAPH_ROOTS:
        packages = json.loads((ROOT / prefix / "package-lock.json").read_text())["packages"]
        parents = [entry for name, entry in packages.items() if name.endswith("/@mapbox/node-pre-gyp")]
        archives = [entry for name, entry in packages.items() if name.endswith("/tar")]
        require(len(parents) == 1 and parents[0]["version"] == record["patchedVersion"] and parents[0]["integrity"] == integrity(data), "Maintained parent lock mismatch: " + prefix)
        require(len(archives) == 1 and archives[0]["version"].startswith("8."), "Archive dependency stays on tar 8: " + prefix)
    verify_installed(ROOT / "node_modules/@mapbox/node-pre-gyp", archive_files(data))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    record = json.loads((SOURCE / "UPSTREAM.json").read_text())
    target = ROOT / "vendor" / ("mapbox-node-pre-gyp-" + record["patchedVersion"] + ".tgz")
    data = build(record)
    if args.check:
        check(target, data, record)
    else:
        require(not target.is_symlink(), "Maintained archive output must remain local")
        target.write_bytes(data)
    print("Maintained native package helper " + ("verified" if args.check else "reproduced"))


if __name__ == "__main__":
    main()
