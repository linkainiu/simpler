#!/usr/bin/env python3
# Copyright (c) PyPTO Contributors.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.
# -----------------------------------------------------------------------------------------------------------
"""Build the latest model SWA replay from an upstream materialized A5 snapshot."""

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from compile_kernels import HERE, REPO, SOURCES, SUITE, WORKLOAD, compile_kernel_set, sha256, swa_tasks
from prepare_plan import build_converter, convert_plan, read_records, validate_source


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def capture(command):
    return subprocess.check_output([str(arg) for arg in command], text=True)


def copy_snapshot(source, destination, tools, *, rebuild_bundled_callable=False):
    case = json.loads((source / "case.json").read_text())
    source_spec = json.loads((WORKLOAD / "source.json").read_text())["cases"]["swa"]
    if (case["flavor"], case["case"], case["device_count"], case["source"]) != (
        "pypto_lib_latest",
        "swa",
        1,
        source_spec,
    ):
        raise ValueError("Expected a materialized SWA matching the current upstream model and task table")
    lines = (source / "rank0.txt").read_text().splitlines()
    if (
        lines[:2] != ["DSV41_NATIVE_V1", "1 0"]
        or (source / "slice.txt").read_text().split() != ["8", "34"]
        or (source / "snapshot.txt").read_text().split() != ["rank0"]
        or (source / "rank1.txt").exists()
    ):
        raise ValueError("Expected a completed single-device SWA snapshot")
    plan = source / "plan-rank0.bin"
    validate_source(read_records(tools / "record-tool", plan))
    manifest = json.loads((SOURCES / "manifest.json").read_text())
    base = manifest["entry_signature"]
    extras = len(case["ranks"][0]["boundary_buffers"])
    signature = base + [3] * extras
    if not rebuild_bundled_callable:
        description = json.loads(capture([tools / "native-runner", "--describe-callable", source / "callable.bin"]))
        original = {kernel["id"]: kernel["signature"] for kernel in description["kernels"]}
        if original != {kernel["func_id"]: kernel["signature"] for kernel in manifest["kernels"]}:
            raise ValueError("Source callable signatures differ from the model kernel manifest")
        if description["signature"] != signature:
            raise ValueError("Snapshot entry signature differs from source and captured boundary buffers")
    files = {"case.json", "rank0.txt", "slice.txt", "snapshot.txt", "plan-rank0.bin"}
    tensors = lines[3 : 3 + int(lines[2])]
    if len(tensors) != int(lines[2]) or len(tensors) != len(signature):
        raise ValueError("Snapshot tensor count differs from the entry signature")
    references = set()
    for index, line in enumerate(tensors):
        fields = shlex.split(line)
        filename = Path(fields[-1])
        if len(filename.parts) != 1 or filename.name in (".", "..") or filename.is_absolute():
            raise ValueError(f"Invalid input path for tensor {index}")
        size = int(fields[2])
        actual = (source / filename).stat().st_size
        if (
            fields[0] not in ("DEVICE", "HOST")
            or fields[-2] not in ("REPEAT", "RAW")
            or size < 1
            or actual < 1
            or (size % actual if fields[-2] == "REPEAT" else size != actual)
        ):
            raise ValueError(f"Input initializer does not cover tensor {index}")
        files.add(filename.as_posix())
        if signature[index] in (2, 3) and fields[0] == "DEVICE":
            reference = f"reference/{index}.bin"
            if (source / reference).stat().st_size not in (1, size):
                raise ValueError(f"Reference length differs for tensor {index}")
            references.add(reference)
    if not references or references != {p.relative_to(source).as_posix() for p in (source / "reference").glob("*.bin")}:
        raise ValueError("Snapshot reference set differs from writable device tensors")
    hashes = {}
    for name in sorted(files | references):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)
        hashes[name] = sha256(target)
    return {"signature": signature, "files": hashes, "reference_count": len(references)}


FIXTURE = HERE / "fixtures"
ARCHIVE = "swa.tar.xz"


def freeze(args):
    source, output = args.bundle.resolve(), args.output.resolve()
    if output.exists():
        raise ValueError("Fixture output already exists; use a new directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        files = Path(temp) / "files"
        packed = Path(temp) / "packed"
        packed.mkdir()
        metadata = copy_snapshot(source, files, args.tools.resolve())
        shutil.copyfile(source / "callable.bin", files / "callable.bin")
        hashes = {**metadata["files"], "callable.bin": sha256(files / "callable.bin")}
        archive = packed / ARCHIVE
        with tarfile.open(archive, "w:xz", format=tarfile.USTAR_FORMAT) as tar:
            for name in sorted(hashes):
                path = files / name
                member = tarfile.TarInfo(name)
                member.size, member.mode = path.stat().st_size, 0o644
                with path.open("rb") as data:
                    tar.addfile(member, data)
        save(
            packed / "fixture.json",
            {
                "source_revision": args.source_revision,
                "model": json.loads((SOURCES / "manifest.json").read_text())["origin"],
                "case": "pypto_lib_latest/swa",
                "reference_count": metadata["reference_count"],
                "source": json.loads((source / "case.json").read_text())["source"],
                "archive": ARCHIVE,
                "archive_sha256": sha256(archive),
                "files": hashes,
            },
        )
        packed.rename(output)


def unpack_fixture(destination, fixture=FIXTURE):
    manifest = json.loads((fixture / "fixture.json").read_text())
    archive = fixture / ARCHIVE
    if manifest["archive"] != ARCHIVE or sha256(archive) != manifest["archive_sha256"]:
        raise ValueError("Bundled SWA archive checksum differs from the fixture manifest")
    hashes = manifest["files"]
    with tarfile.open(archive, "r:xz") as tar:
        members = tar.getmembers()
        if sorted(member.name for member in members) != sorted(hashes):
            raise ValueError("Bundled SWA member list differs from the fixture manifest")
        for member in members:
            if not member.isfile() or Path(member.name).is_absolute() or ".." in Path(member.name).parts:
                raise ValueError(f"Invalid SWA fixture member: {member.name}")
            target = destination / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            data = tar.extractfile(member)
            if data is None:
                raise ValueError(f"Missing SWA fixture payload: {member.name}")
            with data, target.open("wb") as output:
                shutil.copyfileobj(data, output)
            if sha256(target) != hashes[member.name]:
                raise ValueError(f"Bundled SWA file checksum differs: {member.name}")
    return manifest


def build(args):
    if args.jobs < 1 or not (args.pto_isa / "include/pto").is_dir():
        raise ValueError("Need positive --jobs and --pto-isa containing include/pto")
    build_dir = (args.build_dir or HERE / "build" / args.platform).resolve()
    build_dir.mkdir(parents=True, exist_ok=True)
    if (build_dir / "bundle").exists():
        raise ValueError("Bundle already exists; use a new --build-dir")
    with tempfile.TemporaryDirectory(prefix="bundle.preparing-", dir=build_dir) as temporary:
        bundle = Path(temporary) / "bundle"
        bundle.mkdir()
        if args.bundle is None:
            source = Path(temporary) / "source"
            unpack_fixture(source)
        else:
            source = args.bundle.resolve()
        build_bundle(args, build_dir, bundle, source)
        bundle.rename(build_dir / "bundle")
    print(f"Built {args.platform} replay bundle: {build_dir / 'bundle'} (offline)")


def build_bundle(args, build_dir, bundle, source):
    tools = build_dir / "host"
    subprocess.run(
        [
            "cmake",
            "-S",
            str(SUITE / "production"),
            "-B",
            str(tools),
            "-G",
            "Ninja",
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DCMAKE_CXX_COMPILER={args.cxx}",
            f"-DSIMPLER_ROOT={REPO}",
            f"-DSIMPLER_PLATFORM_A6={int(args.platform == 'a6')}",
        ],
        check=True,
    )
    subprocess.run(
        [
            "cmake",
            "--build",
            str(tools),
            "--target",
            "native-runner",
            "replay",
            "record-tool",
            "--parallel",
            str(args.jobs),
        ],
        check=True,
    )
    metadata = copy_snapshot(
        source, bundle, tools, rebuild_bundled_callable=args.platform == "a6" and args.bundle is None
    )
    tasks = swa_tasks()
    ids = {k for _, slots in tasks.values() for k in slots if k >= 0}
    manifest = json.loads((SOURCES / "manifest.json").read_text())
    kernels = [k for k in manifest["kernels"] if k["func_id"] in ids]
    save(
        bundle / "name_map.json",
        {
            "level": 2,
            "orchestrator_name": "SWA",
            "callable_id_to_name": {str(k["func_id"]): k["name"] for k in kernels},
        },
    )
    binary_dir = build_dir / "kernels"
    binary_dir.mkdir(exist_ok=True)
    compiled = compile_kernel_set(args.platform, args.pto_isa, binary_dir, args.jobs)
    executions = sum(blocks * sum(k >= 0 for k in slots) for blocks, slots in tasks.values())
    if args.platform == "a6":
        converter = tools / "adapt-plan"
        build_converter(args.cxx, converter)
        plan = bundle / "plan-rank0.bin"
        converted = build_dir / "plan-a6.bin"
        executions = convert_plan(tools / "record-tool", converter, plan, converted, args.five_block_t0)
        converted.replace(plan)
    runner = tools / "native-runner"
    original_callable = source / "callable.bin"
    if args.platform == "a5":
        # Original full-model registration fixes the starting cache set of every kernel.
        # Validate the rebuilt active images and keep every child at its source offset.
        image = original_callable.read_bytes()
        layout = json.loads(capture([runner, "--describe-layout", original_callable]))
        children = {k["id"]: k for k in layout["kernels"]}
        for record in compiled:
            child = children[record["id"]]
            offset, size = child["binary_offset"], child["binary_size"]
            if image[offset : offset + size] != (binary_dir / record["file"]).read_bytes():
                raise ValueError(f"A5 kernel differs from the source snapshot: {record['name']}")
        subprocess.run(
            [runner, "--repack-orchestration", original_callable, tools / "libreplay.so", bundle / "callable.bin"],
            check=True,
        )
    else:
        assemble_a6(tools, bundle, build_dir, binary_dir, compiled, kernels, metadata)
    case_path = bundle / "case.json"
    case = json.loads(case_path.read_text())
    case["source"]["executions"] = executions
    save(case_path, case)
    save(
        build_dir / "build.json",
        {
            "platform": args.platform,
            "source_commit": capture(["git", "-C", REPO, "rev-parse", "HEAD"]).strip(),
            "model": manifest["origin"],
            "tasks": len(tasks),
            "t0_blocks": 5 if args.five_block_t0 else tasks[8][0],
            "executions": executions,
            "source_snapshot_files": metadata["files"],
            "reference_count": metadata["reference_count"],
            "source_callable_sha256": sha256(original_callable),
            "plan_sha256": sha256(bundle / "plan-rank0.bin"),
            "callable_sha256": sha256(bundle / "callable.bin"),
            "runner_sha256": sha256(tools / "native-runner"),
            "replay_sha256": sha256(tools / "libreplay.so"),
            "pto_isa_commit": capture(["git", "-C", args.pto_isa, "rev-parse", "HEAD"]).strip(),
            "kernels": compiled,
        },
    )


def assemble_a6(tools, bundle, build_dir, binary_dir, compiled, kernels, metadata):
    def signature(values):
        return f"{len(values)} " + " ".join(map(str, values))

    rows = [signature(metadata["signature"]), str(len(kernels))]
    for kernel, record in zip(kernels, compiled, strict=True):
        rows.append(
            f"{kernel['func_id']} {signature(kernel['signature'])} "
            + json.dumps(str(binary_dir / record.get("registration_file", record["file"])), ensure_ascii=False)
        )
    assembly = build_dir / "assembly.txt"
    assembly.write_text("\n".join(rows) + "\n")
    subprocess.run(
        [
            str(tools / "native-runner"),
            "--assemble-orchestration",
            str(assembly),
            str(tools / "libreplay.so"),
            str(bundle / "callable.bin"),
        ],
        check=True,
    )
    expected = {
        "signature": metadata["signature"],
        "kernels": [{"id": k["func_id"], "signature": k["signature"]} for k in kernels],
    }
    if json.loads(capture([tools / "native-runner", "--describe-callable", bundle / "callable.bin"])) != expected:
        raise ValueError("Assembled replay callable differs from the SWA signatures")


def build_t0_control(args):
    """Reassemble the 005 A6 replay with the original, uninstrumented C++ t0."""
    sys.path.insert(0, str(REPO))
    from simpler_setup.elf_parser import extract_text_section  # noqa: PLC0415
    from simpler_setup.kernel_compiler import KernelCompiler  # noqa: PLC0415

    replay, output = args.replay.resolve(), args.output.resolve()
    build = json.loads((replay / "build.json").read_text())
    bundle, tools = replay / "bundle", replay / "host"
    image = bundle / "callable.bin"
    if build["platform"] != "a6" or sha256(image) != build["callable_sha256"]:
        raise ValueError("Expected a verified A6 replay")
    if (
        sha256(tools / "libreplay.so") != build["replay_sha256"]
        or sha256(tools / "native-runner") != build["runner_sha256"]
    ):
        raise ValueError("Runner or replay adapter differs from the candidate build")
    if capture(["git", "-C", args.pto_isa, "rev-parse", "HEAD"]).strip() != build["pto_isa_commit"]:
        raise ValueError("Use the candidate build's PTO-ISA revision")
    if output.exists() or output.is_relative_to(replay):
        raise ValueError("Choose a new control bundle directory outside the candidate replay")

    source = HERE / "kernels/hc_collapse_norm.cpp"
    candidate = next(k for k in build["kernels"] if k["id"] == 6)
    if candidate["name"] != "hc_collapse_norm" or candidate["source_sha256"] != sha256(source) or candidate["vf_llvm"]:
        raise ValueError("Candidate t0 does not match this checkout")
    baseline = "392fae8b8efa15dc65cff15e6ce1f764ecd60d9a"
    manifest = json.loads((SOURCES / "manifest.json").read_text())["kernels"]
    specs = {k["func_id"]: k for k in manifest}
    children = [specs[k["id"]] for k in build["kernels"]]
    runner = tools / "native-runner"
    expected = json.loads(capture([runner, "--describe-callable", image]))

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        work = Path(tmp)
        old_source = work / source.name
        old_source.write_bytes(
            subprocess.check_output(["git", "-C", REPO, "show", f"{baseline}:{source.relative_to(REPO)}"])
        )
        compiler = KernelCompiler("a6")
        includes = compiler.get_orchestration_include_dirs("host_build_graph") + [
            str(SOURCES / item) for item in specs[6]["include_dirs"]
        ]
        control_text = extract_text_section(
            compiler.compile_incore(
                str(old_source), core_type="aiv", pto_isa_root=str(args.pto_isa.resolve()), extra_include_dirs=includes
            )
        )
        binaries = work / "kernels"
        shutil.copytree(replay / "kernels", binaries)
        (binaries / candidate["registration_file"]).write_bytes(control_text)
        control = work / "bundle"
        shutil.copytree(bundle, control)
        assemble_a6(tools, control, work, binaries, build["kernels"], children, expected)

        def payloads(path):
            data = path.read_bytes()
            layout = json.loads(capture([runner, "--describe-layout", path]))
            return {
                k["id"]: data[k["binary_offset"] : k["binary_offset"] + k["binary_size"]] for k in layout["kernels"]
            }

        before, after = payloads(image), payloads(control / "callable.bin")
        if (
            before.keys() != after.keys()
            or len(after) != 19
            or after[6] != control_text
            or {k for k in before if before[k] != after[k]} != {6}
        ):
            raise ValueError("Expected exactly one changed kernel payload (func 6)")
        candidate_hash = hashlib.sha256(before[6]).hexdigest()
        if candidate_hash != candidate["binary_sha256"]:
            raise ValueError("Candidate t0 payload differs from its build manifest")
        print(f"t0 SHA256: control={hashlib.sha256(after[6]).hexdigest()} candidate={candidate_hash}")
        control.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freezer = commands.add_parser("freeze", help="Export a verified upstream materialized SWA into a portable archive")
    freezer.add_argument("--bundle", type=Path, required=True)
    freezer.add_argument("--tools", type=Path, required=True, help="Matching native-runner and record-tool directory")
    freezer.add_argument("--source-revision", required=True, help="Commit used for the upstream A5 capture")
    freezer.add_argument("--output", type=Path, required=True)
    compile_case = commands.add_parser("build", help="Compile SWA kernels and assemble a native replay")
    compile_case.add_argument("--platform", choices=["a5", "a6"], default="a5")
    compile_case.add_argument(
        "--bundle", type=Path, help="Override bundled SWA with materialized cases/pypto_lib_latest/swa"
    )
    compile_case.add_argument("--pto-isa", type=Path, default=REPO / "build/pto-isa")
    compile_case.add_argument(
        "--five-block-t0", action="store_true", help="Use five A6 vector blocks for source task 8"
    )
    compile_case.add_argument("--build-dir", type=Path)
    compile_case.add_argument("--cxx", default=os.environ.get("CXX", "c++"))
    compile_case.add_argument("--jobs", type=int, default=4)
    control = commands.add_parser("t0-control", help="Build the uninstrumented 005 t0 control from an A6 replay")
    control.add_argument("--replay", type=Path, required=True, help="Candidate build directory produced by build")
    control.add_argument("--output", type=Path, required=True, help="New control bundle directory")
    control.add_argument("--pto-isa", type=Path, default=REPO / "build/pto-isa")
    args = parser.parse_args()
    if args.command == "freeze":
        freeze(args)
    elif args.command == "t0-control":
        build_t0_control(args)
    else:
        if args.five_block_t0 and args.platform != "a6":
            parser.error("--five-block-t0 requires --platform a6")
        build(args)


if __name__ == "__main__":
    main()
