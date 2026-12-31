#!/usr/bin/env python3
"""Explicit per-project A/B/C mode. No editor control, implicit generation or QA approval."""
import argparse
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import wave

import prepare_voice_text
import workflow_guard as guard

BRANCHES = ("A", "B", "C")
PARTS = BRANCHES + ("body",)
FOLDER = "three-openings"
# The agent checks the actual user's intent. Accept only an isolated affirmative clause.
REQUEST = re.compile(r"(?:请|我要|我想|帮我|请帮我)?(?:本期(?:视频)?|本次|这次|这个项目|这条视频)?"
                     r"(?:请)?(?:使用|用|采用|启用|开启|打开|切换到|切换为|沿用)三开头模式[。！!]?")


def active(root):
    if not (root / "index.json").is_file():
        raise ValueError("本期尚未明确启用三开头模式")
    data = guard.load(root / "index.json")
    if (data.get("project") != str(root.parent) or data.get("active") is not True
            or not REQUEST.fullmatch(data.get("request", ""))):
        raise ValueError("本期未明确启用三开头模式或已停用")
    return data


def project_for(state_path):
    for parent in state_path.resolve().parents:
        if parent.name == FOLDER:
            active(parent)
            return parent
    raise ValueError("三开头模式的工作流必须在明确启用的本期 three-openings/ 内")


def ack_siblings(source_path, record, targets, observation, manifest):
    """Share only a live, explicitly acknowledged packet. Never copy decisions or stage exits."""
    root = project_for(source_path)
    packet_id = record["source"]["id"]
    updates = {}
    for target in targets:
        path = target.expanduser().resolve()
        if path == source_path or project_for(path) != root:
            raise ValueError("仅可同一期不同台账共用本次读取")
        state = guard.load(path)
        if (state.get("schema_version") != 3 or "three_openings" not in state["features"]
                or not any(p["id"] == packet_id for s in state["route"] for p in guard.packets(state, s, manifest))):
            raise ValueError("目标台账不需要该版本的阅读包或未启用三开头模式")
        state["reads"][packet_id] = dict(record, epoch=state["epoch"], acknowledged=True,
                                         observation_ref=observation, trust="agent_attested",
                                         shared_from=str(source_path))
        guard.event(state, "read_acknowledged", receipt=record["receipt"], shared_from=str(source_path),
                    observation_ref=observation, trust="agent_attested")
        updates[path] = state
    for path, state in updates.items():
        guard.save(path, state)


def ref(path):
    return {"path": str(path.resolve()), "sha256": guard.file_hash(path)}


def checked(item):
    path = Path(item["path"])
    if guard.file_hash(path) != item["sha256"]:
        raise ValueError(f"复用文件已变化，请恢复原件或另存修订：{path}")
    return path


def plan(data, script, out):
    doc = guard.load(script)
    if not isinstance(doc, dict):
        raise ValueError("需要一份包含三个开头和正文的定稿对象")
    openings = doc.get("openings")
    if doc.get("script_status") != "final" or not isinstance(openings, dict) or set(openings) != set(BRANCHES):
        raise ValueError("需要已定稿的 openings.A/B/C 和 body")
    parts = dict(openings, body=doc.get("body"))
    for key, value in parts.items():
        parts[key], _ = prepare_voice_text.prepare({"script_status": "final", "narration_text": value})
    if len({parts[k] for k in BRANCHES}) != 3:
        raise ValueError("三版开头相同或重复，请核对定稿")
    if any(parts[k].endswith(parts["body"]) for k in BRANCHES):
        raise ValueError("开头中疑似已包含公共正文，请核对分界")
    if parts == data.get("parts"):
        raise ValueError("稿件未变，复用原计划，不重复配音")
    if data.get("spoken"):
        jobs = {k: v for k, v in parts.items() if v != data["spoken"][k]}
    else:
        jobs = {"A_full": parts["A"] + " " + parts["body"], "B": parts["B"], "C": parts["C"]}
    result = {}
    for name, text in jobs.items():
        path = out / (name + ".json")
        guard.save(path, {"script_status": "final", "revision": out.name, "narration_text": text})
        result[name] = ref(path)
    frozen = out / "script.json"
    shutil.copyfile(script, frozen)
    data.update(parts=parts, pending=result, script=ref(frozen))
    return {"source": ref(script), "script": data["script"], "jobs": result}


def read_pcm(path):
    with wave.open(str(path), "rb") as f:
        fmt = (f.getnchannels(), f.getsampwidth(), f.getframerate())
        if fmt[0] not in (1, 2) or fmt[1] != 2 or f.getcomptype() != "NONE":
            raise ValueError("仅接受单声道或双声道 PCM16 WAV 工作副本")
        samples = f.readframes(f.getnframes())
        if not samples or len(samples) != f.getnframes() * fmt[0] * fmt[1]:
            raise ValueError(f"音频为空或截断：{path}")
    return fmt, samples


def write_pcm(path, fmt, samples):
    with wave.open(str(path), "wb") as f:
        f.setparams((*fmt, 0, "NONE", "not compressed"))
        f.writeframes(samples)
    if read_pcm(path) != (fmt, samples):
        raise ValueError("音频写入后复核不一致")
    return ref(path)


def assemble(data, args, out):
    jobs = data.get("pending", {})
    sources = {k: getattr(args, k.lower()) for k in ("A_full",) + PARTS if getattr(args, k.lower())}
    if not sources or (jobs and set(sources) != set(jobs)):
        raise ValueError(f"输入必须匹配本轮任务：{list(jobs)}")
    if not jobs and (len(sources) != 1 or not args.reason or not data.get("clips") or "A_full" in sources):
        raise ValueError("原稿重录仅替换一个指定开头或正文，需 --reason")
    if ("A_full" in sources) != (args.cut_sample is not None):
        raise ValueError("首次组装须指定自然停顿处的 --cut-sample，后续只换独立段")
    checked(data["script"])
    for job in jobs.values():
        checked(job)
    clips = dict(data.get("clips", {}))
    pieces = {}
    fmt = None
    for key in PARTS:
        if key in sources or (key in ("A", "body") and "A_full" in sources):
            continue
        fmt, pieces[key] = read_pcm(checked(clips[key]))
    for name, source in sources.items():
        spec, pcm = read_pcm(source)
        if fmt and spec != fmt:
            raise ValueError("声道、位深或采样率不一致，请统一工作副本规格")
        fmt = spec
        if name == "A_full":
            cut = args.cut_sample * fmt[0] * fmt[1]
            if not 0 < cut < len(pcm):
                raise ValueError("切点须在 A 完整音轨内部")
            pieces["A"], pieces["body"] = pcm[:cut], pcm[cut:]
        else:
            pieces[name] = pcm
    if len({pieces[k] for k in BRANCHES}) != 3:
        raise ValueError("开头音频重复，请核对输入")
    changed = set(sources) if "A_full" not in sources else set(PARTS)
    for name in sorted(changed):
        if name in clips and read_pcm(checked(clips[name])) == (fmt, pieces[name]):
            raise ValueError(f"{name} 与旧录音逐采样相同，请核对重录文件，保留待办")
        clips[name] = write_pcm(out / (name + ".wav"), fmt, pieces[name])
    tracks = data.setdefault("tracks", {})
    updated = {}
    for name in BRANCHES:
        if name not in changed and "body" not in changed:
            checked(tracks[name])
            continue
        audio = write_pcm(out / (name + "_full.wav"), fmt, pieces[name] + pieces["body"])
        start = len(pieces[name]) // (fmt[0] * fmt[1])
        audio.update(body_start_sample=start, sample_rate=fmt[2], body_start_seconds=start / fmt[2],
                     body_sha256=clips["body"]["sha256"])
        tracks[name] = updated[name] = audio
        data["videos"].pop(name, None)
    data.update(clips=clips, pending={}, spoken=data["parts"])
    return {"inputs": {k: ref(p) for k, p in sources.items()}, "clips": clips,
            "updated": updated, "reason": args.reason, "cut_sample": args.cut_sample}


def next_version(data, name):
    return 1 + sum(e.get("branch") == name for e in data["history"])


def picture(path):
    meta = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_data_hash", "sha256", "-show_entries",
        "stream=codec_name,codec_tag_string,width,height,pix_fmt,avg_frame_rate,time_base,extradata_hash:"
        "packet=stream_index,flags,data_hash,pts", "-of", "json", str(path.resolve())]))
    stream = meta["streams"][0]
    packets = [p for p in meta["packets"] if p["stream_index"] == 0]
    if (stream["codec_name"] != "h264" or not stream.get("extradata_hash") or not packets
            or "K" not in packets[0]["flags"]):
        raise ValueError("需要从独立关键帧开始的 H.264 画面")
    fps = Fraction(stream["avg_frame_rate"])
    step = 1 / (fps * Fraction(stream["time_base"]))
    if any(abs(t - i * step) > 1 for i, t in enumerate(sorted(p["pts"] for p in packets))):
        raise ValueError("画面时间轴不连续，请从工程合成")
    return stream, [p["data_hash"] for p in packets], len(meta["streams"])


def join(data, args, root):
    """Optional video-only cache fast path. No quality state is advanced here."""
    dest = args.output.resolve()
    if (dest.exists() or dest.suffix.lower() not in (".mov", ".mp4")
            or not dest.is_relative_to(root.parent) or dest.is_relative_to(guard.ROOT)):
        raise ValueError("请指定本期工程内未使用的 MOV 或 MP4 路径")
    if data.get("pending"):
        raise ValueError("有未完成的配音任务")
    head, part1, n1 = picture(args.opening)
    body, part2, n2 = picture(args.body)
    if head != body or n1 != 1 or n2 != 1:
        raise ValueError("两个缓存必须是编码参数一致的纯画面，请从工程合成")
    fps = Fraction(head["avg_frame_rate"])
    track = data.get("tracks", {}).get(args.branch)
    if track:
        checked(track)
        if args.silent or abs(track["body_start_seconds"] * fps - len(part1)) > 1:
            raise ValueError("接点与本版旁白不符或缺少混音，请从工程合成")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        listing = Path(tmp) / "parts.ffconcat"
        files = [str(p.resolve().as_posix()) for p in (args.opening, args.body)]
        if any("\n" in f or "\r" in f for f in files):
            raise ValueError("路径不能含换行")
        listing.write_text("".join("file '" + f.replace("'", "'\\''") + "'\n" for f in files), encoding="utf-8")
        candidate = Path(tmp) / dest.name
        cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "concat", "-safe", "0",
               "-auto_convert", "0", "-i", str(listing)]
        if args.mix:
            fmt, pcm = read_pcm(args.mix)
            if abs(len(pcm) * fps / (fmt[0]*fmt[1]*fmt[2]) - len(part1) - len(part2)) > 1:
                raise ValueError("完整混音与画面总长相差超过一帧")
            cmd += ["-i", str(args.mix.resolve()), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "192k"]
        subprocess.run(cmd + ["-c:v", "copy", "-movflags", "+faststart", str(candidate)], check=True)
        stream, packets, count = picture(candidate)
        if packets != part1 + part2 or stream["avg_frame_rate"] != head["avg_frame_rate"] or count != (2 if args.mix else 1):
            raise ValueError("画面数据包或轨道发生变化，请从工程合成")
        os.link(candidate, dest)
    return {"candidate": ref(dest), "opening_frames": len(part1), "body_frames": len(part2),
            "body_source": ref(args.body), "picture_packets_equal": True, "review": "pending"}


def record(data, args, root):
    """Index a finished delivery only after checking the existing per-render gates."""
    name = args.branch
    state = guard.load(args.workflow)
    if (project_for(args.workflow) != root or "three_openings" not in state["features"]
            or state["mode"] not in ("full", "edit", "font_only")):
        raise ValueError("需要本项目对应分支的成片工作流")
    if data.get("pending") or (state["voice"] != "none" and name not in data.get("tracks", {})):
        raise ValueError("先完成本轮旁白组装")
    manifest = guard.load(guard.MANIFEST)
    guard.prerequisites(state, "delivery", manifest)
    guard.fresh(state, "delivery", manifest)
    if state["voice"] != "none":
        track = data["tracks"][name]
        checked(track)
        if not any(s["file_snapshots"].get(track["path"]) == track["sha256"] for s in state["stages"].values()):
            raise ValueError("成片台账没有绑定本分支当前完整旁白，请核对实测句轴或交付证据")
    outputs = [a for a in state["stages"]["delivery"]["artifacts"] if a.get("role") == "video"]
    if len(outputs) != 1:
        raise ValueError("每版交付须明确登记一条已审成片")
    video = ref(Path(outputs[0]["path"]))
    version = next_version(data, name)
    if Path(video["path"]).stem != f"{name}_v{version}":
        raise ValueError(f"请使用新版本名 {name}_v{version}，保留历史成片")
    body = ref(args.body)
    for other, old in data["videos"].items():
        if other != name and old["video"]["sha256"] == video["sha256"]:
            raise ValueError("不能将同一成片冒充不同开头")
    if data.get("shared") and data["shared"] != body:
        if not args.new_body:
            raise ValueError("正文清单与当前版本不同。仅公共正文获准改版时可用 --new-body")
        checked(data["shared"])
        data["videos"].clear()
    data["shared"] = body
    item = {"branch": name, "version": version, "video": video, "workflow": str(args.workflow.resolve()),
            "opening": ref(args.opening), "shared": body, "reason": args.reason,
            "voice": data.get("tracks", {}).get(name) if state["voice"] != "none" else None}
    data["videos"][name] = item
    return item


def run(args):
    root = (args.project.expanduser().resolve() / FOLDER).resolve()
    if root.is_relative_to(guard.ROOT) or root.parent != args.project.expanduser().resolve():
        raise ValueError("请使用安装目录外独立项目，不可重定向模式目录")
    index = root / "index.json"
    action = args.command
    if action == "init":
        request = re.sub(r"\s+", "", args.request)
        if not REQUEST.fullmatch(request):
            raise ValueError("需要用户对本项目明确下达启用三开头模式的指令")
        data = guard.load(index) if index.exists() else {"project": str(root.parent), "history": [], "videos": {}}
        if data.get("active") or data["project"] != str(root.parent):
            raise ValueError("已启用或项目不匹配，禁止重置")
        data.update(active=True, request=request)
        event = {"request": request}
    elif action == "status":
        data = guard.load(index)
        names = (args.branch,) if args.branch else BRANCHES
        result = {k: data.get(k) for k in ("project", "active", "request", "script", "pending", "shared")}
        result["next"] = {k: f"{k}_v{next_version(data,k)}" for k in names}
        for field in ("clips", "tracks", "videos"):
            result[field] = {k:v for k,v in data.get(field, {}).items() if k in names or k == "body"}
        if args.branch:
            result["last_record"] = next((e for e in reversed(data["history"])
                                          if e.get("branch") == args.branch and args.branch not in result["videos"]), None)
        return result
    else:
        data = active(root)
        if action == "stop":
            data["active"] = False
            event = {}
        elif action == "record":
            event = record(data, args, root)
        elif action == "join":
            return join(data, args, root)
        else:
            out = root / f"{action}_{len(data['history']) + 1:03d}"
            out.mkdir(exist_ok=False)
            try:
                event = plan(data, args.script, out) if action == "plan" else assemble(data, args, out)
            except Exception:
                # Only this command's freshly created, uncommitted output.
                shutil.rmtree(out)
                raise
    data["history"].append({"action": action, **event})
    guard.save(index, data)
    return {"index": str(index), "action": action, **event}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init")
    p.add_argument("--request", required=True)
    sub.add_parser("stop")
    p = sub.add_parser("status")
    p.add_argument("--branch", choices=BRANCHES)
    p = sub.add_parser("plan")
    p.add_argument("--script", type=Path, required=True)
    p = sub.add_parser("assemble")
    for key in ("a-full", "a", "b", "c", "body"):
        p.add_argument("--" + key, type=Path)
    p.add_argument("--cut-sample", type=int)
    p.add_argument("--reason")
    p = sub.add_parser("join", help="Combine compatible video-only renders with an optional final mix")
    p.add_argument("--branch", choices=BRANCHES, required=True)
    for key in ("opening", "body", "output"):
        p.add_argument("--" + key, type=Path, required=True)
    sound = p.add_mutually_exclusive_group(required=True)
    sound.add_argument("--mix", type=Path)
    sound.add_argument("--silent", action="store_true")
    p = sub.add_parser("record")
    p.add_argument("--branch", choices=BRANCHES, required=True)
    p.add_argument("--new-body", action="store_true")
    for key in ("workflow", "opening", "body"):
        p.add_argument("--" + key, type=Path, required=True)
    p.add_argument("--reason", required=True)
    try:
        print(json.dumps(run(parser.parse_args()), ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, EOFError, IndexError, ZeroDivisionError, wave.Error, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
