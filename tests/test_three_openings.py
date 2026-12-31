"""Local fixtures only. No desktop, TTS, or real reviewer attestations."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import three_openings as tri
import workflow_guard as guard
import test_workflow


class OpeningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve() / "一期 测试"
        self.root = self.project / "three-openings"
        self.source = self.project / "定稿.json"
        self.script = {"script_status": "final", "openings": {"A": "甲。", "B": "乙？", "C": "丙！"}, "body": "公共正文。"}

    def command(self, *args, ok=True, state=None, project=None):
        tool = guard if state else tri
        argv = ["guard", "--state", str(state)] if state else ["tri", "--project", str(project or self.project)]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv + list(map(str, args))), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tool.main()
        self.assertEqual(code, 0 if ok else 1, err.getvalue() + out.getvalue())
        return json.loads(out.getvalue()) if ok else err.getvalue()

    def start(self):
        self.command("init", "--request", "使用三开头模式")

    def plan(self, ok=True):
        guard.save(self.source, self.script)
        return self.command("plan", "--script", self.source, ok=ok)

    def audio(self, name, value, count, rate=8000):
        path = self.project / (name + ".wav")
        tri.write_pcm(path, (2, 2, rate), struct.pack("<hh", value, -value) * count)
        return path

    def assemble(self):
        self.start()
        jobs = self.plan()["jobs"]
        self.assertEqual({k:guard.load(v["path"])["narration_text"] for k,v in jobs.items()},
                         {"A_full":"甲。 公共正文。", "B":"乙？", "C":"丙！"})
        a = self.audio("a", 1, 11200)
        b = self.audio("b", 2, 2400)
        c = self.audio("c", 3, 3600)
        return self.command("assemble", "--a-full", a, "--cut-sample", 3200, "--b", b, "--c", c)

    def test_no_auto_enable_or_cross_project(self):
        for request in ("不使用三开头模式", "我能使用三开头模式吗？", "做三版", "A/B/C", "三开头模式",
                        "文案例子：使用三开头模式", "请把三开头模式写进技能"):
            self.command("init","--request",request, ok=False)
        self.assertFalse(self.root.exists())
        branch = self.root / "A/workflow.json"
        normal = ("init","--mode","voice","--voice","jianying")
        self.command(*normal, "--features","three_openings", state=branch, ok=False)
        self.assertFalse(branch.exists())
        self.start()
        single = self.project / "workflow.json"
        self.command(*normal, state=single)
        state = guard.load(single)
        manifest = guard.load(guard.MANIFEST)
        self.assertEqual(state["route"], manifest["routes"]["voice"])
        self.assertEqual(state["features"], [])
        self.assertFalse(any("three-openings.md" in p["path"] for p in guard.packets(state,"intake",manifest)))
        self.command(*normal, "--features","three_openings", state=branch)
        other = self.project.parent / "另一期/three-openings/A/workflow.json"
        self.command(*normal, "--features","three_openings", state=other, ok=False)
        self.command("stop")
        self.command("plan","--stage","intake", state=branch, ok=False)
        self.command("plan","--stage","intake", state=single)
        self.command("init", "--request","采用三开头模式")
        self.command("plan","--stage","intake", state=branch)

    def test_read_reuse_is_live_specific_and_revocable(self):
        self.start()
        a, b, c = [self.root / k / "workflow.json" for k in "ABC"]
        for path in (a, b, c):
            self.command("init","--mode","voice","--voice","jianying","--features","three_openings", state=path)
        packets = self.command("plan","--stage","intake",state=a)["packets"]
        n = next(i for i,p in enumerate(packets,1) if Path(p["path"]).name == "three-openings.md")
        r = self.command("read","--stage","intake","--chunk",n,state=a)
        ack = ("ack","--receipt",r["receipt"],"--observation-ref","synthetic fixture","--also-state",b,"--also-state",c)
        self.command(*ack,"--end-marker","wrong",state=a,ok=False)
        self.assertEqual(guard.load(b)["reads"], {})
        self.command(*ack,"--end-marker",r["END_READ"],state=a)
        for path in (a,b,c):
            state = guard.load(path)
            self.assertEqual(len(state["reads"]),1)
            self.assertTrue(state["reads"][r["packet"]["id"]]["acknowledged"])
            self.assertFalse(state["stages"])
        self.command("resume",state=c)
        state = guard.load(c)
        self.assertNotEqual(state["reads"][r["packet"]["id"]]["epoch"],state["epoch"])
        self.command(*ack,"--end-marker",r["END_READ"],state=a,ok=False)

    def test_body_follows_each_complete_opening_without_duration_target(self):
        self.start()
        self.plan()
        rate = 8000
        lengths = {"A": 8 * rate, "B": 4 * rate, "C": 17 * rate + 321}
        # Distinct PCM for the pain point, product demonstration, and common body.
        pain = struct.pack("<hh", 10, -10) * (3 * rate)
        body = struct.pack("<hh", 20, -20) * rate
        openings = {k: pain + struct.pack("<hh", i, -i) * (n - 3 * rate)
                    for i, (k, n) in enumerate(lengths.items(), 1)}
        for k, pcm in openings.items():
            tri.write_pcm(self.project / (k + ".wav"), (2, 2, rate), pcm + (body if k == "A" else b""))
        result = self.command("assemble", "--a-full", self.project / "A.wav", "--cut-sample", lengths["A"],
                              "--b", self.project / "B.wav", "--c", self.project / "C.wav")
        for k, opening in openings.items():
            track = result["updated"][k]
            self.assertEqual(track["body_start_sample"], lengths[k])
            self.assertEqual(tri.read_pcm(tri.checked(track))[1], opening + body)

    def test_assembly_and_revision(self):
        original = self.assemble()
        tracks = original["updated"]
        body = tri.read_pcm(tri.checked(original["clips"]["body"]))[1]
        for key, n in zip("ABC",(3200,2400,3600)):
            self.assertEqual(tracks[key]["body_start_sample"], n)
            self.assertEqual(tri.read_pcm(tri.checked(tracks[key]))[1][n*4:],body)
        self.assertEqual(tracks["A"]["sha256"], original["inputs"]["A_full"]["sha256"])
        locked = self.command("status")["script"]
        self.script["openings"]["B"] = "乙改。"
        self.assertEqual(list(self.plan()["jobs"]),["B"])
        self.assertEqual(guard.load(tri.checked(locked))["openings"]["B"],"乙？")
        self.command("assemble","--a",self.audio("bad",10,2000),ok=False)
        self.command("assemble","--b",original["clips"]["B"]["path"],ok=False)
        self.assertEqual(set(self.command("status")["pending"]),{"B"})
        change = self.command("assemble","--b",self.audio("new-b",4,3010))
        self.assertEqual(list(change["updated"]),["B"])
        current = self.command("status")["tracks"]
        for key in ("A","C"):
            self.assertEqual(current[key],tracks[key])
        tri.checked(tracks["B"])
        self.assertEqual(tri.read_pcm(tri.checked(current["B"]))[1][3010*4:],body)
        self.script["body"] = "变更正文。"
        self.assertEqual(list(self.plan()["jobs"]),["body"])
        again = self.command("assemble","--body",self.audio("body",6,5100))
        self.assertEqual(set(again["updated"]),set("ABC"))
        for k in "ABC":
            self.assertEqual(again["clips"][k],change["clips"][k])
        self.assertEqual(set(self.command("assemble","--a",self.audio("new-a",7,3100),
                                          "--reason","revoice A")["updated"]),{"A"})

    def test_reject_drafts_malformed_or_stale_audio(self):
        self.start()
        self.script["script_status"] = "draft"
        self.plan(ok=False)
        self.script["script_status"] = "final"
        self.script["openings"].pop("B")
        self.plan(ok=False)
        self.script["openings"]["B"] = "乙！"
        job = self.plan()["jobs"]["B"]
        original = guard.load(self.root/"index.json")
        a, b, c = [self.audio(k,i,4000) for i,k in enumerate("abc",1)]
        args = ("assemble","--a-full",a,"--b",b,"--cut-sample")
        for n,path in ((0,c),(4000,c),(2000,b),(2000,self.audio("wrong",8,2000,16000))):
            self.command(*args,n,"--c",path,ok=False)
        Path(job["path"]).write_text("{}",encoding="utf-8")
        self.command(*args,2000,"--c",c,ok=False)
        self.assertEqual(guard.load(self.root/"index.json"),original)
        self.assertFalse(list(self.root.glob("assemble_*")))

    @staticmethod
    def picture(path, color, frames=30, fps=30):
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",f"color=c={color}:s=64x64:r={fps}",
                        "-frames:v",str(frames),"-an","-c:v","libx264",str(path)],check=True)
        return path

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "media tools unavailable")
    def test_join_preserves_body_and_rejects_wrong_timing(self):
        assembled = self.assemble()
        tracks = assembled["updated"]
        body = self.picture(self.root/"正文共用.mp4","white")
        original = tri.ref(body)
        for branch,color,frames in zip("ABC",("green","red","blue"),(12,9,14)):
            opening = self.picture(self.root/f"'{branch}' 开头.mp4",color,frames)
            dest = self.root/f"{branch}_v1.mov"
            args = ("join","--branch",branch,"--body",body,"--opening",opening,"--output",dest)
            self.command(*args,"--silent",ok=False)
            self.command(*args,"--mix",assembled["clips"]["body"]["path"],ok=False)
            self.assertFalse(dest.exists())
            report = self.command(*args,"--mix",tracks[branch]["path"])
            self.assertEqual(report["review"],"pending")
            self.assertEqual(report["body_source"],original)
            self.assertEqual(tri.picture(dest)[1][frames:],tri.picture(body)[1])
            self.assertEqual([s["codec_name"] for s in guard.media_info(dest)["streams"]],["h264","aac"])
            subprocess.run(["ffmpeg","-v","error","-xerror","-i",str(dest),"-f","null","-"],check=True)
            self.command(*args,"--mix",tracks[branch]["path"],ok=False)
        self.assertFalse(self.command("status")["videos"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "media tools unavailable")
    def test_only_reviewed_versions_enter_video_index(self):
        self.start()
        body = self.root/"body.json"
        cache = self.picture(self.root/"shared.mp4","white")
        guard.save(body,{"fixture":"common second half"})
        expected = {"width":64,"height":64,"fps":30,"frames":60,"duration_seconds":2,"container":"mp4"}
        for version,color in [("A_v1","red"),("B_v1","blue"),("C_v1","green"),("B_v2","yellow")]:
            g = test_workflow.GateTests()
            g.root = self.root / version
            g.state_file = g.root / "workflow.json"
            g.manifest = guard.load(guard.MANIFEST)
            g.call("init","--mode","full","--voice","none","--subtitles","none","--features","three_openings")
            g.quality_fixture(collect=False,render=False)
            g.video = g.root/(version+".mp4")
            opening = self.picture(g.root/"intro.mp4",color)
            self.command("join","--branch",version[0],"--opening",opening,"--body",cache,
                         "--silent","--output",g.video)
            g.call("quality-evidence","--video",g.video,"--out",g.root/"evidence")
            args = ("record","--branch",version[0],"--workflow",g.state_file,"--opening",g.plan_path,
                    "--body",body,"--reason","test only")
            self.command(*args,ok=False)
            for stage in g.state()["route"]:
                if stage=="review":
                    g.register_review()
                artifacts = []
                if stage=="rough_edit":
                    artifacts = [{"path":str(g.timeline_path),"role":"timeline"}]
                if stage in ("export","delivery"):
                    artifacts = [{"path":str(g.video),"role":"video","expected":expected}]
                g.finish(stage,artifacts)
            if version == "B_v1":
                other = self.root/"another-body.json"
                guard.save(other,{"fixture":"different body"})
                self.command(*(other if x == body else x for x in args),ok=False)
                self.assertEqual(set(self.command("status")["videos"]),{"A"})
            self.command(*args)
            self.command(*args,ok=False)
            if version == "C_v1":
                self.assertEqual(set(self.command("status")["videos"]),set("ABC"))
        videos = self.command("status")["videos"]
        self.assertEqual({k:v["version"] for k,v in videos.items()},{"A":1,"B":2,"C":1})
        status = self.command("status","--branch","B")
        self.assertEqual(status["next"],{"B":"B_v3"})
        self.assertEqual(set(status["videos"]),{"B"})
        self.assertTrue((self.root/"B_v1/B_v1.mp4").is_file())
