"""The NixOS unit against fakes: su/sudo that really prompt over a pty, a temp
config folder, fake system profiles, and a systemd-run that runs jobs at once
and records timers. Nothing here touches the real system."""
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from admin import root as R
from admin import server as SV
from admin import system as S


def script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


class FakeRoot:
    """Runs commands as the test user, as if root."""

    def __init__(self):
        self.commands = []

    def run(self, command, timeout=120.0):
        self.commands.append(command)
        r = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout + r.stderr


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        t = self.tmp
        self.config, self.profiles, self.state, self.jobdir = t / "etc-nixos", t / "profiles", t / "state", t / "jobs"
        self.bin = t / "bin"
        for d in (self.config, self.profiles, self.state, self.bin):
            d.mkdir()
        # Three generations; 3 runs and is the boot default, 2 was booted.
        self.store = t / "store"
        for n, ver in ((1, "25.05.1"), (2, "25.11.1"), (3, "25.11.2")):
            g = self.store / f"gen{n}"
            (g / "kernel-modules/lib/modules/6.18.5").mkdir(parents=True)
            (g / "nixos-version").write_text(ver)
            (g / "bin").mkdir()
            script(g / "bin/switch-to-configuration", f'echo "activated gen{n} ($1)" >> {t}/activations\n')
            os.symlink(g, self.profiles / f"system-{n}-link")
        os.symlink("system-3-link", self.profiles / "system")
        self.current, self.booted = t / "current", t / "booted"
        os.symlink(self.store / "gen3", self.current)
        os.symlink(self.store / "gen2", self.booted)
        # A systemd-run that runs the job now and records timers for later.
        script(self.bin / "systemd-run", f'''
log=""; timer=""; last=""
for a in "$@"; do
  case "$a" in StandardOutput=append:*) log="${{a#StandardOutput=append:}}";; --on-active=*) timer=1;; esac
  last="$a"
done
if [ -n "$timer" ]; then echo "$last" >> {t}/timers; exit 0; fi
sh "$last" >> "$log" 2>&1
''')
        script(self.bin / "nixos-rebuild", 'echo "nixos-rebuild $*"; [ -z "$FAIL_REBUILD" ]\n')
        script(self.bin / "nix-env", f'echo "nix-env $*" >> {t}/activations\n')
        script(self.bin / "nix-instantiate",
               'if grep -q BROKEN "$2"; then echo "error: syntax error, unexpected end of file at $2:3:1" >&2; exit 1; fi\n')
        patches = {"CONFIG": self.config, "PROFILES": self.profiles, "SYSTEM_PROFILE": self.profiles / "system",
                   "CURRENT": self.current, "BOOTED": self.booted, "STATE": self.state,
                   "JOBDIR": self.jobdir, "SYSTEMD_RUN": str(self.bin / "systemd-run"), "CONFIRM_S": 60}
        for k, v in patches.items():
            p = mock.patch.object(S, k, v)
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}",
                                           "NIXOS_ADMIN_NIX_INSTANTIATE": str(self.bin / "nix-instantiate")})
        env.start()
        self.addCleanup(env.stop)
        self.root = FakeRoot()

    def fire_timers(self):
        """What systemd would do when the rollback timers go off."""
        for line in (self.tmp / "timers").read_text().splitlines():
            subprocess.run(["sh", line])

    def activations(self):
        try:
            return (self.tmp / "activations").read_text()
        except FileNotFoundError:
            return ""


class RootRunner(unittest.TestCase):
    """su and sudo really prompt over a terminal; the runner types the password."""

    def setUp(self):
        d = Path(tempfile.mkdtemp())
        # su -l root -c CMD
        su = script(d / "su", 'printf "Password: "; read pw\n'
                              'if [ "$pw" = secret ]; then [ "$4" = "id -u" ] && { echo 0; exit 0; }; exec sh -c "$4"; fi\n'
                              'echo "su: Authentication failure"; exit 1\n')
        # sudo -S -k -p PROMPT -- /bin/sh -lc CMD: asks again after a wrong one.
        sudo = script(d / "sudo", 'printf "Password: "; read pw\n'
                                  'while [ "$pw" != userpw ]; do echo "Sorry, try again."; printf "Password: "; read pw; done\n'
                                  '[ "$8" = "id -u" ] && { echo 0; exit 0; }; exec sh -c "$8"\n')
        p = mock.patch.dict(os.environ, {"NIXOS_ADMIN_SU": str(su), "NIXOS_ADMIN_SUDO": str(sudo)})
        p.start()
        self.addCleanup(p.stop)

    def test_su(self):
        self.assertEqual(R.verify("secret"), "su")
        code, out = R.run("su", "secret", "echo hello; echo oops >&2; exit 3")
        self.assertEqual(code, 3)
        self.assertIn("hello\n", out)
        self.assertIn("oops", out)
        self.assertNotIn("secret", out)       # the password isn't echoed back

    def test_sudo_fallback_and_refusal(self):
        self.assertEqual(R.verify("userpw"), "sudo")      # su refuses it, sudo takes it
        t0 = time.time()
        with self.assertRaises(R.AuthError):
            R.verify("nope")
        self.assertLess(time.time() - t0, 20)             # sudo asking again doesn't hang


class Files(Base):
    def test_paths_stay_inside(self):
        os.symlink("/etc", self.config / "escape")
        for bad in ("../x", "a/../../x", "", "escape/passwd"):
            with self.assertRaises(S.ActionError, msg=bad):
                S.safe_path(bad)
        self.assertEqual(S.safe_path("/hosts/box.nix"), self.config / "hosts/box.nix")

    def test_write_backs_up_and_keeps_mode(self):
        f = self.config / "configuration.nix"
        f.write_text("{ }\n")
        f.chmod(0o640)
        r = S.write_file("configuration.nix", "{ networking.hostName = \"box\"; }\n", self.root)
        self.assertEqual(f.read_text(), "{ networking.hostName = \"box\"; }\n")
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o640)
        self.assertIn("+{ networking.hostName", r["diff"])
        self.assertEqual(S.read_backup("configuration.nix", r["backup"]), "{ }\n")
        self.assertEqual([b["name"] for b in S.backups("configuration.nix")], [r["backup"]])

    def test_syntax_check(self):
        (self.config / "configuration.nix").write_text("{ }\n")
        with self.assertRaises(S.ValidationError) as cm:
            S.write_file("configuration.nix", "{ BROKEN\n", self.root)
        self.assertIn("configuration.nix:3:1", str(cm.exception))   # the temp file's name is swapped out
        self.assertEqual((self.config / "configuration.nix").read_text(), "{ }\n")
        r = S.write_file("configuration.nix", "{ BROKEN\n", self.root, force=True)
        self.assertIn("doesn't parse", r["warning"])

    def test_new_file_and_delete(self):
        S.write_file("modules/extra.nix", "{ }\n", self.root)
        self.assertEqual([f["path"] for f in S.list_files(self.root)], ["modules/extra.nix"])
        r = S.delete_file("modules/extra.nix", self.root)
        self.assertFalse((self.config / "modules/extra.nix").exists())
        self.assertEqual(S.read_backup("modules/extra.nix", r["backup"]), "{ }\n")


class FlakeInAGitRepo(Base):
    """A config in the owner's git repo, outside /etc/nixos (like ~/Desktop/nix-config)."""

    def setUp(self):
        super().setUp()
        (self.config / "flake.nix").write_text("{ outputs = _: { }; }\n")
        (self.config / "flake.lock").write_text("{}\n")
        subprocess.run(["git", "init", "-q", str(self.config)], check=True)
        subprocess.run(["git", "-C", str(self.config), "add", "-A"], check=True)

    def test_new_files_are_tracked(self):
        r = S.write_file("modules/new.nix", "{ }\n", self.root)
        self.assertIsNone(r["warning"])
        tracked = subprocess.run(["git", "-C", str(self.config), "ls-files"], capture_output=True, text=True).stdout
        self.assertIn("modules/new.nix", tracked)

    def test_rebuild_names_the_flake_and_keeps_the_lock_owner(self):
        job = S.rebuild(self.root, "build")
        v = S.JOBS.view(job["id"])
        self.assertIn(f"--flake {self.config}#", v["log"])          # the fake nixos-rebuild echoes its args
        self.assertIn("chown --reference=", v["command"])
        self.assertEqual(v["state"], "done")
        with mock.patch.dict(os.environ, {"FAIL_REBUILD": "1"}):
            failed = S.rebuild(self.root, "build")
        self.assertEqual(S.JOBS.view(failed["id"])["state"], "failed")   # the chown doesn't hide a failure


class Generations(Base):
    def test_listing(self):
        gens = {g["number"]: g for g in S.generations()}
        self.assertEqual(sorted(gens), [1, 2, 3])
        self.assertTrue(gens[3]["current"] and gens[3]["default"] and not gens[3]["booted"])
        self.assertTrue(gens[2]["booted"])
        self.assertEqual((gens[1]["version"], gens[1]["kernel"]), ("25.05.1", "6.18.5"))
        f = S.facts()
        self.assertEqual((f["nixos"], f["generation"], f["booted"], f["default"]), (True, 3, 2, 3))

    def test_delete_refuses_live_ones(self):
        for n in (3, 2):
            with self.assertRaises(S.ActionError):
                S.delete_generations(self.root, numbers=[n])
        S.delete_generations(self.root, numbers=[1])
        self.assertIn("--delete-generations 1", self.root.commands[-1] + open(next(self.jobdir.glob("*.sh"))).read())


class Activation(Base):
    def test_switch_unconfirmed_rolls_back(self):
        job = S.rebuild(self.root, "switch")
        v = S.JOBS.view(job["id"])
        self.assertEqual(v["state"], "awaiting confirmation")
        self.assertIn("nixos-rebuild switch", v["log"])
        self.assertIn("Auto-rollback armed", v["log"])
        self.assertEqual(S.facts()["pending"]["id"], job["id"])
        with self.assertRaises(S.ActionError):                 # one pending activation at a time
            S.rebuild(self.root, "switch")
        self.fire_timers()                                     # nobody confirmed
        self.assertIn("--switch-generation 3", self.activations())
        self.assertIn("activated gen3 (switch)", self.activations())
        v = S.JOBS.view(job["id"])
        self.assertEqual(v["state"], "rolled back")
        self.assertIn("Not confirmed within 60s", v["log"])

    def test_confirmed_switch_stays(self):
        job = S.rebuild(self.root, "switch")
        S.JOBS.confirm(job["id"])
        self.assertEqual(S.JOBS.view(job["id"])["state"], "confirmed")
        self.fire_timers()
        self.assertEqual(self.activations(), "")               # the timer found the confirmation
        self.assertIsNone(S.facts()["pending"])

    def test_failed_rebuild_arms_nothing(self):
        with mock.patch.dict(os.environ, {"FAIL_REBUILD": "1"}):
            job = S.rebuild(self.root, "switch")
        self.assertEqual(S.JOBS.view(job["id"])["state"], "failed")
        self.assertFalse((self.tmp / "timers").exists())

    def test_switch_generation_and_rollback(self):
        job = S.rollback(self.root)                            # 3 -> 2
        self.assertEqual(job["title"], "switch to generation 2")
        self.assertIn("--switch-generation 2", self.activations())
        S.JOBS.confirm(job["id"])
        with self.assertRaises(S.ActionError):
            S.switch_generation(self.root, 9)

    def test_lost_only_when_quiet(self):
        """A job whose unit seems gone is "lost" only once its log has been quiet
        a while: a switch re-executes systemd, and systemctl fails meanwhile."""
        job = S.rebuild(self.root, "build")
        (self.jobdir / f"{job['id']}.exit").unlink()      # as if still running
        meta_file = S.JOBS.meta_dir / f"{job['id']}.json"
        meta = json.loads(meta_file.read_text())
        meta["started"] -= 120
        meta_file.write_text(json.dumps(meta))
        log = self.jobdir / f"{job['id']}.log"
        with mock.patch.object(S, "_unit_active", return_value=False):
            self.assertEqual(S.JOBS.view(job["id"])["state"], "running")   # log just written
            os.utime(log, (time.time() - 120, time.time() - 120))
            self.assertEqual(S.JOBS.view(job["id"])["state"], "lost")
        self.assertIn('export HOME="${HOME:-/root}"', (self.jobdir / f"{job['id']}.sh").read_text())

    def test_root_owns_what_root_runs(self):
        job = S.rebuild(self.root, "build")
        setup = self.root.commands[-1]
        self.assertIn(f"install -m 700", setup)                # scripts copied in by root
        self.assertNotIn(str(self.state), setup.split("systemd-run")[1])   # never run from the user's folder
        self.assertEqual(S.JOBS.view(job["id"])["state"], "done")


class UsbWrite(Base):
    """Writing the follower stick. The fake dd copies into a file and never opens
    the device; the devices named don't exist. The fake findmnt and umount keep
    the stick's mounts in files, one per partition."""

    DEV = "/dev/sdzz"

    def setUp(self):
        super().setUp()
        t = self.tmp
        self.nixstore = t / "nix-store"
        (self.nixstore / "abc-iso" / "iso").mkdir(parents=True)
        self.iso = self.nixstore / "abc-iso" / "iso" / "nixos.iso"
        self.iso.write_bytes(b"ISO" * 1000)
        p = mock.patch.object(S, "STORE", self.nixstore)
        p.start()
        self.addCleanup(p.stop)
        (t / "mnt").mkdir()
        self.disk(tran="usb", mount=None)
        script(self.bin / "lsblk", f"""
case "$*" in
  *-J*) cat {t}/lsblk.json ;;
  *TYPE,TRAN*) cat {t}/typetran ;;
  *PATH*) printf '%s\\n' {self.DEV} {self.DEV}1 ;;
  *TYPE*) cat {t}/types ;;
esac
""")
        script(self.bin / "findmnt", f"""
prev=; for a; do [ "$prev" = -S ] && src="$a"; prev="$a"; done
f={t}/mnt/$(basename "$src"); [ -s "$f" ] || exit 1; cat "$f"
""")
        script(self.bin / "umount", f"""
echo "$*" >> {t}/umounted
[ -e {t}/busy ] && exit 32
for a; do last="$a"; done; rm -f {t}/mnt/$(basename "$last")
""")
        script(self.bin / "blockdev", "exit 0\n")
        script(self.bin / "dd", f"""
for a in "$@"; do case "$a" in if=*) i="${{a#if=}}";; of=*) echo "$a" > {t}/dd-of;; esac; done
if [ "$i" = {self.DEV} ]; then cat {t}/written; exit 0; fi
cp "$i" {t}/written
if [ -e {t}/corrupt ]; then printf BAD > {t}/written; fi
""")

    def disk(self, tran="usb", mount=None, type_="disk", size=32 << 30, inner="part", root_mount="same"):
        """The stick as lsblk shows it to the unit, and its mounts as the root job finds them."""
        child = {"path": self.DEV + "1", "type": inner, "mountpoints": [mount]}
        (self.tmp / "lsblk.json").write_text(json.dumps({"blockdevices": [
            {"path": self.DEV, "type": type_, "tran": tran, "size": size, "vendor": "SanDisk",
             "model": "Ultra", "mountpoints": [None], "children": [child]}]}))
        (self.tmp / "typetran").write_text(f"{type_} {tran}\n")
        (self.tmp / "types").write_text(f"{type_}\n{inner}\n")
        seen = mount if root_mount == "same" else root_mount
        (self.tmp / "mnt" / "sdzz1").write_text(seen + "\n" if seen else "")

    def run_job(self):
        job = S.usb_write(self.root, self.DEV, str(self.iso))
        return S.JOBS.view(job["id"])

    def test_lsblk_from_the_system_profile(self):
        """On the box the service's PATH (devenv) has no util-linux: lsblk is found
        in the system profile instead."""
        sysbin = self.tmp / "sw-bin"
        sysbin.mkdir()
        (self.bin / "lsblk").rename(sysbin / "lsblk")
        with mock.patch.object(S, "SYS_BIN", str(sysbin)), \
                mock.patch.object(S.shutil, "which", return_value=None):
            self.assertEqual(S._disk(self.DEV)["model"], "SanDisk Ultra")

    def test_writes_the_image(self):
        v = self.run_job()
        self.assertEqual(v["state"], "done", v["log"])
        self.assertIn("SanDisk Ultra", v["title"])
        self.assertEqual((self.tmp / "written").read_bytes(), self.iso.read_bytes())
        self.assertEqual((self.tmp / "dd-of").read_text().strip(), f"of={self.DEV}")
        self.assertIn("reads back the same", v["log"])
        self.assertIn("the stick is ready", v["log"])
        self.assertFalse((self.tmp / "umounted").exists())

    def test_unmounts_the_desktops_mount(self):
        """The server's desktop mounts every stick plugged in: the write takes that down itself."""
        self.disk(mount="/run/media/dumbledoor/NIXOS-GRAPH")
        v = self.run_job()
        self.assertEqual(v["state"], "done", v["log"])
        self.assertEqual((self.tmp / "umounted").read_text().split(), ["-A", self.DEV + "1"])
        self.assertIn("Unmounting", v["log"])
        self.assertEqual((self.tmp / "written").read_bytes(), self.iso.read_bytes())

    def test_a_busy_mount_stops_it(self):
        self.disk(mount="/run/media/dumbledoor/STICK")
        (self.tmp / "busy").touch()
        v = self.run_job()
        self.assertEqual(v["state"], "failed")
        self.assertIn("Couldn't unmount", v["log"])
        self.assertFalse((self.tmp / "written").exists())

    def test_a_bad_stick_fails_the_check(self):
        (self.tmp / "corrupt").touch()
        v = self.run_job()
        self.assertEqual(v["state"], "failed")
        self.assertIn("doesn't read back the same", v["log"])
        self.assertNotIn("the stick is ready", v["log"])

    def test_refuses_before_asking_root(self):
        cases = [("/dev/nvme0n1", str(self.iso), "USB stick"),
                 ("/dev/sda1", str(self.iso), "USB stick"),
                 (self.DEV, str(self.tmp / "elsewhere.iso"), "Nix store"),
                 (self.DEV, str(self.nixstore / "abc-iso"), "Nix store")]
        (self.tmp / "elsewhere.iso").write_text("x")
        for dev, img, why in cases:
            with self.assertRaises(S.ActionError) as e:
                S.usb_write(self.root, dev, img)
            self.assertIn(why, str(e.exception))
        self.disk(tran="sata")
        with self.assertRaises(S.ActionError):
            S.usb_write(self.root, self.DEV, str(self.iso))
        for mount in ("/srv/data", "[SWAP]", "/", "/run/medias/x"):
            self.disk(mount=mount)
            with self.assertRaises(S.ActionError) as e:
                S.usb_write(self.root, self.DEV, str(self.iso))
            self.assertIn("not a desktop's mount", str(e.exception))
        self.disk(inner="crypt")
        with self.assertRaises(S.ActionError) as e:
            S.usb_write(self.root, self.DEV, str(self.iso))
        self.assertIn("crypt", str(e.exception))
        self.disk(size=100)
        with self.assertRaises(S.ActionError) as e:
            S.usb_write(self.root, self.DEV, str(self.iso))
        self.assertIn("doesn't fit", str(e.exception))
        self.assertEqual(self.root.commands, [])

    def test_root_checks_again(self):
        """Between the check and the write, the stick was swapped for another disk."""
        (self.tmp / "typetran").write_text("disk sata\n")
        v = self.run_job()
        self.assertEqual(v["state"], "failed")
        self.assertIn("not a whole USB disk", v["log"])

    def test_root_refuses_a_mount_it_didnt_expect(self):
        """By the time root looks, the stick is mounted somewhere that isn't a desktop's automount."""
        self.disk(mount=None, root_mount="/srv/data")
        v = self.run_job()
        self.assertEqual(v["state"], "failed")
        self.assertIn("not a desktop's mount", v["log"])
        self.assertFalse((self.tmp / "umounted").exists())
        self.assertFalse((self.tmp / "written").exists())

    def test_root_refuses_crypt(self):
        (self.tmp / "types").write_text("disk\npart\ncrypt\n")
        v = self.run_job()
        self.assertEqual(v["state"], "failed")
        self.assertIn("more than plain partitions", v["log"])
        self.assertFalse((self.tmp / "written").exists())


class Api(Base):
    def setUp(self):
        super().setUp()
        d = self.tmp
        su = script(d / "su", 'printf "Password: "; read pw\n'
                              'if [ "$pw" = secret ]; then [ "$4" = "id -u" ] && { echo 0; exit 0; }; exec sh -c "$4"; fi\n'
                              'echo "su: Authentication failure"; exit 1\n')
        sudo = script(d / "sudo", 'printf "Password: "; read pw; echo "Sorry, try again."; printf "Password: "; read pw\n')
        p = mock.patch.dict(os.environ, {"NIXOS_ADMIN_SU": str(su), "NIXOS_ADMIN_SUDO": str(sudo)})
        p.start()
        self.addCleanup(p.stop)
        sessions = mock.patch.object(SV, "SESSIONS", SV.Sessions())
        sessions.start()
        self.addCleanup(sessions.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), SV.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        (self.config / "configuration.nix").write_text("{ }\n")

    def req(self, method, path, body=None, token=""):
        r = urllib.request.Request(self.base + path, method=method,
                                   data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Content-Type": "application/json", "X-Nixos-Token": token})
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_locked_until_unlocked(self):
        code, st = self.req("GET", "/api/status")
        self.assertEqual((code, st["unlocked"], st["generation"]), (200, False, 3))
        self.assertEqual(self.req("GET", "/api/files")[0], 401)
        self.assertEqual(self.req("GET", "/api/file?path=configuration.nix")[0], 401)
        with mock.patch.object(SV.time, "sleep"):
            self.assertEqual(self.req("POST", "/api/unlock", {"password": "wrong"})[0], 403)
        code, r = self.req("POST", "/api/unlock", {"password": "secret"})
        self.assertEqual((code, r["method"]), (200, "su"))
        tok = r["token"]
        self.assertTrue(self.req("GET", "/api/status", token=tok)[1]["unlocked"])
        code, f = self.req("GET", "/api/file?path=configuration.nix", token=tok)
        self.assertEqual((code, f["content"]), (200, "{ }\n"))
        code, r = self.req("POST", "/api/file", {"path": "configuration.nix", "content": "{ BROKEN\n"}, token=tok)
        self.assertEqual(code, 422)
        self.req("POST", "/api/lock", {}, token=tok)
        self.assertEqual(self.req("GET", "/api/files", token=tok)[0], 401)

    def test_lockout(self):
        with mock.patch.object(SV.time, "sleep"):
            codes = [self.req("POST", "/api/unlock", {"password": "wrong"})[0] for _ in range(6)]
            self.assertEqual(codes, [403] * 5 + [429])
            self.assertEqual(self.req("POST", "/api/unlock", {"password": "secret"})[0], 429)

    def test_password_never_logged(self):
        with mock.patch.object(SV.time, "sleep"):
            self.req("POST", "/api/unlock", {"password": "wrong"})
        tok = self.req("POST", "/api/unlock", {"password": "secret"})[1]["token"]
        self.req("POST", "/api/run", {"command": "echo hi"}, token=tok)
        audit = (self.state / "audit.log").read_text()
        self.assertNotIn("secret", audit)
        self.assertIn("run", audit)


if __name__ == "__main__":
    unittest.main()
