#!/usr/bin/env python3
"""Local Wallpaper Engine subscription monitor. Python 3.9+, standard library."""
import argparse
import concurrent.futures
import contextlib
import ctypes
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

APP = "431960"
API = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
HERE = Path(__file__).resolve().parent


def settings():
    path = HERE / "settings.json"
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("settings.json 必须是 JSON 对象")
    return value
MARKER = "WallpaperMonitor generated backup v1"
TASK_MARKER = "WallpaperMonitor interactive daily reminder v1"
LIMIT = 6_000_000


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def timestamp(value):
    try:
        return dt.datetime.fromtimestamp(int(value), dt.timezone.utc).isoformat(timespec="seconds") if int(value) > 0 else None
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_vdf(text):
    # Steam's quoted KeyValues format, including escaped quotes and comments.
    tokens = re.findall(r'//[^\r\n]*|"(?:\\.|[^"\\])*"|[{}]|[^\s{}"]+', text)
    tokens = [t for t in tokens if not t.startswith("//")]
    pos = 0

    def unquote(t):
        if t.startswith('"') and t.endswith('"'):
            return re.sub(r'\\(["\\])', r'\1', t[1:-1])
        return t

    def obj(nested=False):
        nonlocal pos
        result = {}
        while pos < len(tokens):
            key = tokens[pos]
            pos += 1
            if key == "}":
                if not nested:
                    raise ValueError("VDF 中出现多余的右括号")
                return result
            if key == "{" or pos >= len(tokens):
                raise ValueError("VDF 格式不完整")
            val = tokens[pos]
            pos += 1
            result[unquote(key)] = obj(True) if val == "{" else unquote(val)
        if nested:
            raise ValueError("VDF 缺少右括号")
        return result
    return obj()


def read_vdf(path):
    return parse_vdf(path.read_text(encoding="utf-8-sig"))


def ci_get(mapping, key, default=None):
    if not isinstance(mapping, dict):
        return default
    return next((v for k, v in mapping.items() if k.casefold() == key.casefold()), default)


def steam_root(explicit):
    if explicit:
        root = Path(explicit).expanduser().resolve()
    else:
        candidates = []
        if os.name == "nt":
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                    candidates.append(Path(winreg.QueryValueEx(key, "SteamPath")[0]))
            except OSError:
                pass
        candidates.append(Path(r"D:\Play\Steam"))
        root = next((p.resolve() for p in candidates if (p / "steamapps/workshop").is_dir()), None)
        if root is None:
            raise ValueError("找不到 Steam，请使用 --steam-root 指定安装目录")
    if not (root / "steamapps/workshop").is_dir():
        raise ValueError(f"Steam 目录无效 {root}")
    return root


def subscriptions(root, explicit):
    if explicit:
        path = Path(explicit).resolve()
    else:
        paths = sorted((root / "userdata").glob("*/ugc/431960_subscriptions.vdf"))
        if len(paths) == 1:
            path = paths[0]
        elif len(paths) > 1:
            recent = []
            login = root / "config/loginusers.vdf"
            if login.exists():
                users = ci_get(read_vdf(login), "users", {})
                for steamid, info in users.items():
                    if ci_get(info, "MostRecent") == "1" and steamid.isdigit():
                        recent.append(str(int(steamid) - 76561197960265728))
            matches = [p for p in paths if p.parts[-3] in recent]
            if len(matches) != 1:
                raise ValueError("发现多个 Steam 账户，请用 --subscriptions 指定订阅 VDF 文件")
            path = matches[0]
        else:
            raise ValueError("找不到 431960_subscriptions.vdf。请先启动 Steam 并同步订阅")
    data = ci_get(read_vdf(path), "subscribedfiles")
    if not isinstance(data, dict) or str(ci_get(data, "appid")) != APP:
        raise ValueError("订阅文件格式或 AppID 不正确，未更新备份")
    items = {}
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        item = str(ci_get(value, "publishedfileid", ""))
        if item.isdigit():
            items[item] = {
                "subscribed_at": timestamp(ci_get(value, "time_subscribed")),
                "disabled_locally": ci_get(value, "disabled_locally") == "1",
            }
    # An incomplete file must never be interpreted as an empty subscription list.
    if not items and any(isinstance(v, dict) for v in data.values()):
        raise ValueError("订阅记录中没有有效 ID，未更新备份")
    return path, items


def read_project(root, item, include_thumbnail=True):
    folder = root / "steamapps/workshop/content" / APP / item
    project = folder / "project.json"
    meta = {}
    try:
        if project.is_file():
            parsed = read_json(project)
            if isinstance(parsed, dict):
                meta = parsed
    except (OSError, ValueError):
        pass
    thumb = None
    name = meta.get("preview")
    if include_thumbnail and isinstance(name, str):
        try:
            candidate = (folder / name).resolve()
            candidate.relative_to(folder.resolve())
            content_name = meta.get("file")
            content = (folder / content_name).resolve() if isinstance(content_name, str) else None
            if candidate.is_file() and candidate != content:
                thumb = image_bytes(candidate)
        except (OSError, ValueError):
            pass
    return meta, folder.is_dir(), project.is_file(), thumb


def image_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def image_bytes(path):
    if path.stat().st_size > LIMIT:
        return None
    data = path.read_bytes()
    ext = image_type(data)
    return compact_image(data) if ext else None


def compact_image(data):
    # Pillow is optional. Without it, keep the original Steam preview.
    ext = image_type(data)
    if not ext:
        return None
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > 30_000_000:
                return ext, data
            im.seek(0)
            image = ImageOps.exif_transpose(im).convert("RGB")
            image.thumbnail((480, 270))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=80, optimize=True)
            reduced = out.getvalue()
            if len(reduced) < len(data):
                return ".jpg", reduced
    except Exception:
        pass
    return ext, data


def log_events(root):
    events = {}
    for path in sorted((root / "logs").glob("workshop_log*.txt")):
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as stream:
                for line in stream:
                    if "[AppID 431960]" not in line:
                        continue
                    m = re.search(r'\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\].*?\b(Subscribed to item|Unsubscribed from item)\s+(\d+)', line, re.I)
                    if m and (m[3] not in events or m[1] >= events[m[3]]["time"]):
                        events[m[3]] = {"time": m[1], "action": m[2].lower()}
        except OSError:
            pass
    return events


def steam_host(url):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(host == h or host.endswith("." + h)
        for h in ("steamusercontent.com", "steamstatic.com", "steamcommunity.com", "akamaihd.net", "steampowered.com"))


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not steam_host(newurl):
            raise ValueError("拒绝非 Steam 地址的重定向")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request_bytes(url, data=None, limit=LIMIT, timeout=18):
    if not steam_host(url):
        raise ValueError("不是 Steam HTTPS 地址")
    opener = urllib.request.build_opener(SafeRedirect())
    request = urllib.request.Request(url, data=data, headers={"User-Agent": "WallpaperMonitor/1.0"})
    with opener.open(request, timeout=timeout) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("响应过大")
    return body


def public_details(ids, warn):
    result = {}
    ids = sorted(set(ids))
    for start in range(0, len(ids), 50):
        batch = ids[start:start + 50]
        form = {"itemcount": str(len(batch))}
        form.update({f"publishedfileids[{i}]": v for i, v in enumerate(batch)})
        try:
            data = request_bytes(API, urllib.parse.urlencode(form).encode("ascii"), limit=5_000_000)
            entries = json.loads(data)["response"]["publishedfiledetails"]
            for entry in entries:
                item = str(entry.get("publishedfileid", ""))
                if item in batch:
                    result[item] = entry
        except (OSError, ValueError, KeyError, TypeError) as exc:
            warn(f"Steam 查询批次失败，保留未知状态 {exc}")
    return result


def resolve_authors(author_ids, known, warn, retry_at=0):
    # Public profile names are optional. SteamID remains available if profiles are private or blocked.
    todo = sorted({a for a in author_ids if a and a not in known})[:80]
    if not todo or time.time() < retry_at:
        return known, retry_at

    def one(author):
        try:
            data = request_bytes(f"https://steamcommunity.com/profiles/{author}/?xml=1", limit=1_000_000, timeout=8)
            name = ET.fromstring(data).findtext("steamID")
            return author, name.strip() if name else None, False
        except urllib.error.HTTPError as exc:
            return author, None, exc.code in (403, 429)
        except (OSError, ValueError, ET.ParseError):
            return author, None, False

    blocked = False
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for start in range(0, len(todo), 3):
            results = list(pool.map(one, todo[start:start + 3]))
            for author, name, denied in results:
                if name:
                    known[author] = name
                blocked |= denied
            if blocked:
                retry_at = int(time.time()) + 86400
                break
    if blocked:
        warn("部分作者公开资料不可访问，保留 SteamID；未完成的名称可在以后补齐")
    return known, retry_at


def message(text, title="壁纸订阅监测", question=False):
    flags = (0x04 | 0x100 | 0x20) if question else 0x40
    return ctypes.windll.user32.MessageBoxW(None, text, title, flags | 0x10000) == 6


def ask(text, gui, default=False):
    if gui:
        return message(text, question=True)
    suffix = " [Y/n] " if default else " [y/N] "
    while True:
        try:
            answer = input(text + suffix).strip().lower()
        except EOFError:
            return False
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("请输入 Y 或 N。")


def say(text, gui):
    if gui:
        message(text)
    else:
        print(text)


@contextlib.contextmanager
def run_lock(data):
    data.mkdir(parents=True, exist_ok=True)
    path = data / "monitor.lock"
    with path.open("a+b") as f:
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("另一个监测进程正在运行")
        else:
            import fcntl
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ValueError("另一个监测进程正在运行")
        try:
            yield
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


def generated_dir(path, data):
    return (not path.is_symlink() and path.resolve().parent == data.resolve()
            and (path / ".wallpaper-monitor").is_file()
            and (path / ".wallpaper-monitor").read_text(encoding="utf-8") == MARKER)


def remove_generated(path, data):
    if path.exists():
        if not generated_dir(path, data):
            raise ValueError(f"拒绝清理非本工具生成的目录 {path}")
        shutil.rmtree(path)


def recover(data):
    current, previous = data / "backup", data / "backup.previous"
    if previous.exists():
        if not generated_dir(previous, data):
            raise ValueError("备份恢复目录不属于本工具")
        if not current.exists():
            previous.rename(current)
        else:
            if not generated_dir(current, data):
                raise ValueError("当前备份目录不属于本工具")
            remove_generated(previous, data)
    if current.exists() and not generated_dir(current, data):
        raise ValueError("当前备份目录不属于本工具，未修改")


def read_state(data):
    path = data / "backup/state.json"
    if not path.exists():
        return None
    state = read_json(path)
    if state.get("version") != 1 or not all(isinstance(state.get(k), dict) for k in ("active", "pending", "invalid")):
        raise ValueError("备份格式不正确，未覆盖")
    return state


def previous_thumb(backup, entry):
    name = entry.get("thumbnail")
    if not isinstance(name, str):
        return None
    try:
        path = (backup / name).resolve()
        path.relative_to(backup.resolve())
        return image_bytes(path) if path.is_file() else None
    except (OSError, ValueError):
        return None


def build(root, subs, old, details, authors, events, backup, warn, manual, collect_thumbnails=True):
    prior = {}
    if old:
        for group in ("active", "pending", "invalid"):
            prior.update(old[group])
    active, pending, invalid, thumbs = {}, {}, {}, {}
    changes = {"added": [], "pending": [], "invalid": [], "restored": [], "local_removed": [], "manual": sorted(manual)}
    for item in sorted(set(subs) | set(prior)):
        before = prior.get(item, {})
        if item in manual:
            continue
        info, folder, project, local_thumb = read_project(root, item, collect_thumbnails)
        remote = details.get(item, {})
        result = remote.get("result")
        was_group = next((g for g in ("active", "pending", "invalid") if old and item in old[g]), None)
        entry = dict(before)
        entry.update({
            "id": item, "title": remote.get("title") or info.get("title") or before.get("title") or item,
            "author_id": str(remote.get("creator") or before.get("author_id") or ""),
            "subscribed": item in subs,
            "subscribed_at": subs.get(item, {}).get("subscribed_at") or before.get("subscribed_at"),
            "created_at": timestamp(remote.get("time_created")) or before.get("created_at"),
            "updated_at": timestamp(remote.get("time_updated")) or before.get("updated_at"),
            "local_folder": folder, "local_project": project,
            "last_checked_at": now(),
        })
        entry["author"] = authors.get(entry["author_id"]) or before.get("author") or info.get("author") or None
        if item in events:
            entry["last_steam_log"] = events[item]
        if before.get("local_folder") and not folder:
            changes["local_removed"].append(item)
        if not before and item in subs:
            changes["added"].append(item)
        if result == 9:
            group, reason = "invalid", "Steam 公开接口返回不可用，疑似失效；也可能是隐私或权限变化"
        elif result == 1 and item in subs:
            group, reason = "active", None
        elif was_group == "invalid" and result is None:
            group, reason = "invalid", before.get("reason", "之前公开详情不可用，本次未核实")
        elif item not in subs:
            group, reason = "pending", "已不在本地订阅列表，无法判断是否本人取消"
        else:
            group, reason = "active", None
        if group == "active":
            if was_group in ("pending", "invalid"):
                changes["restored"].append(item)
            if not folder:
                entry["local_warning"] = "订阅仍在，但本地壁纸目录不存在"
            else:
                entry.pop("local_warning", None)
        else:
            entry["reason"] = reason
            entry.setdefault("first_flagged_at", now())
            if was_group != group:
                changes[group].append(item)
        if group == "active":
            entry.pop("reason", None)
            entry.pop("first_flagged_at", None)
        thumb = (local_thumb or previous_thumb(backup, before)) if collect_thumbnails else None
        if collect_thumbnails and not thumb and remote.get("preview_url"):
            try:
                body = request_bytes(remote["preview_url"], limit=LIMIT)
                ext = image_type(body)
                if ext:
                    thumb = compact_image(body)
            except (OSError, ValueError):
                pass
        entry.pop("thumbnail", None)
        if thumb:
            prefix = "缩略图" if group == "active" else ("已失效/缩略图" if group == "invalid" else "待确认/缩略图")
            rel = f"{prefix}/{item}{thumb[0]}"
            entry["thumbnail"] = rel
            thumbs[rel] = thumb[1]
        {"active": active, "pending": pending, "invalid": invalid}[group][item] = entry
    used_authors = {entry.get("author_id") for group in (active, pending, invalid) for entry in group.values()}
    return {"version": 1, "saved_at": now(), "active": active, "pending": pending,
            "invalid": invalid, "authors": {k: v for k, v in authors.items() if k in used_authors}}, thumbs, changes


def commit(data, state, thumbs, changes):
    stage = data / (".stage-" + uuid.uuid4().hex)
    stage.mkdir()
    (stage / ".wallpaper-monitor").write_text(MARKER, encoding="utf-8")
    try:
        for rel, content in thumbs.items():
            path = stage / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        write_json(stage / "state.json", state)
        write_json(stage / "active.json", list(state["active"].values()))
        catalog = [{"id": e["id"], "title": e.get("title"),
                    "author": e.get("author") or ("SteamID " + e["author_id"] if e.get("author_id") else None),
                    "author_id": e.get("author_id"), "subscribed_at": e.get("subscribed_at"),
                    "created_at": e.get("created_at"), "updated_at": e.get("updated_at"),
                    "thumbnail": e.get("thumbnail")} for e in state["active"].values()]
        write_json(stage / "catalog.json", catalog)
        for key, folder in (("invalid", "已失效"), ("pending", "待确认")):
            (stage / folder).mkdir(exist_ok=True)
            for item, entry in state[key].items():
                write_json(stage / folder / (item + ".json"), entry)
        current, previous = data / "backup", data / "backup.previous"
        if current.exists():
            current.rename(previous)
        try:
            stage.rename(current)
        except OSError:
            if previous.exists() and not current.exists():
                previous.rename(current)
            raise
        if previous.exists():
            remove_generated(previous, data)
    finally:
        if stage.exists():
            remove_generated(stage, data)
    record = data / "记录"
    record.mkdir(exist_ok=True)
    report = {"time": now(), "counts": {k: len(state[k]) for k in ("active", "pending", "invalid")},
              "changes": changes}
    write_json(record / "last-check.json", report)
    with (record / "history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(report, ensure_ascii=False) + "\n")


def size_bytes(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def display_size(n):
    return f"{n / 1048576:.2f} MiB（{n:,} 字节）"


def task_name(data):
    digest = hashlib.sha256(str(data.resolve()).casefold().encode("utf-8")).hexdigest()[:10]
    return "WallpaperSubscriptionMonitor-" + digest


def install_task(args, root, data):
    if os.name != "nt":
        raise ValueError("每日计划仅支持 Windows")
    try:
        hour, minute = map(int, args.time.split(":"))
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError()
    except ValueError:
        raise ValueError("时间格式应为 HH:MM")
    interpreter = Path(sys.executable)
    pythonw = interpreter.with_name("pythonw.exe")
    if not pythonw.is_file():
        raise ValueError("找不到 pythonw.exe，请安装完整的 Windows Python 3")
    user = (os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", "")).strip("\\")
    if not user:
        raise ValueError("无法确定当前 Windows 用户")
    ns = "http://schemas.microsoft.com/windows/2004/02/mit/task"
    ET.register_namespace("", ns)
    def node(parent, tag, text=None, **attrs):
        e = ET.SubElement(parent, "{" + ns + "}" + tag, attrs)
        if text is not None:
            e.text = str(text)
        return e
    task = ET.Element("{" + ns + "}Task", {"version": "1.2"})
    reg = node(task, "RegistrationInfo")
    node(reg, "Description", TASK_MARKER + " " + str(HERE))
    triggers = node(task, "Triggers")
    trigger = node(triggers, "CalendarTrigger")
    start = dt.datetime.now().replace(hour=hour, minute=minute, second=0, microsecond=0)
    if start <= dt.datetime.now():
        start += dt.timedelta(days=1)
    node(trigger, "StartBoundary", start.isoformat())
    node(trigger, "Enabled", "true")
    daily = node(trigger, "ScheduleByDay")
    node(daily, "DaysInterval", "1")
    principals = node(task, "Principals")
    principal = node(principals, "Principal", id="Author")
    node(principal, "UserId", user)
    node(principal, "LogonType", "InteractiveToken")
    node(principal, "RunLevel", "LeastPrivilege")
    settings = node(task, "Settings")
    for tag, value in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                       ("StopIfGoingOnBatteries", "false"), ("StartWhenAvailable", "true"),
                       ("Enabled", "true"), ("ExecutionTimeLimit", "PT2H")):
        node(settings, tag, value)
    actions = node(task, "Actions", Context="Author")
    action = node(actions, "Exec")
    node(action, "Command", str(pythonw))
    command = [str(Path(__file__).resolve()), "--scheduled", "--steam-root", str(root), "--data-dir", str(data)]
    if args.subscriptions:
        command += ["--subscriptions", str(Path(args.subscriptions).resolve())]
    node(action, "Arguments", subprocess.list2cmdline(command))
    node(action, "WorkingDirectory", str(HERE))
    name = task_name(data)
    query = subprocess.run(["schtasks", "/Query", "/TN", name, "/XML"], capture_output=True)
    if query.returncode == 0 and TASK_MARKER.encode("utf-8") not in query.stdout:
        # schtasks may emit UTF-16 depending on locale.
        decoded = query.stdout.decode("utf-16", errors="ignore") + query.stdout.decode("utf-8", errors="ignore")
        if TASK_MARKER not in decoded:
            raise ValueError("同名计划不属于本工具，未覆盖")
    with tempfile.NamedTemporaryFile(suffix=".xml", dir=data, delete=False) as f:
        xml_path = Path(f.name)
    try:
        ET.ElementTree(task).write(xml_path, encoding="utf-16", xml_declaration=True)
        cmd = ["schtasks", "/Create", "/TN", name, "/XML", str(xml_path)]
        if query.returncode == 0:
            cmd.append("/F")
        completed = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
        if completed.returncode:
            raise ValueError("创建计划失败 " + (completed.stderr or completed.stdout).strip())
    finally:
        xml_path.unlink(missing_ok=True)
    print(f"已安装每日 {args.time} 弹窗提醒，任务 {name}")


def remove_task(data):
    name = task_name(data)
    query = subprocess.run(["schtasks", "/Query", "/TN", name, "/XML"], capture_output=True)
    if query.returncode:
        raise ValueError("没有找到本工具的计划任务")
    decoded = query.stdout.decode("utf-16", errors="ignore") + query.stdout.decode("utf-8", errors="ignore")
    if TASK_MARKER not in decoded:
        raise ValueError("同名计划不属于本工具，未删除")
    result = subprocess.run(["schtasks", "/Delete", "/TN", name, "/F"], capture_output=True, text=True, errors="replace")
    if result.returncode:
        raise ValueError("删除计划失败 " + result.stderr.strip())
    print("已移除每日提醒，备份保留。")


def local_summary(root, subs, old):
    previous = set()
    if old:
        for group in ("active", "pending", "invalid"):
            previous.update(old[group])
    missing_local = sum(not (root / "steamapps/workshop/content" / APP / i).is_dir() for i in subs)
    removed_files = 0
    if old:
        for group in ("active", "pending", "invalid"):
            for i, entry in old[group].items():
                if entry.get("local_folder") and not (root / "steamapps/workshop/content" / APP / i).is_dir():
                    removed_files += 1
    return (f"当前本地订阅 {len(subs)} 项\n新增 {len(set(subs) - previous)} 项，"
            f"不在订阅列表 {len(previous - set(subs))} 项\n"
            f"已订阅但本地目录不存在 {missing_local} 项\n"
            f"与上次备份相比，本地目录消失 {removed_files} 项")


def classification_summary(state, changes):
    return (f"有效备份 {len(state['active'])} 项\n"
            f"疑似失效 {len(state['invalid'])} 项，待确认 {len(state['pending'])} 项\n"
            f"本次新增疑似失效 {len(changes['invalid'])} 项，"
            f"待确认 {len(changes['pending'])} 项\n"
            f"本地目录消失 {len(changes['local_removed'])} 项")


def run(args):
    gui = args.scheduled
    data = Path(args.data_dir).expanduser().resolve()
    if args.remove_task:
        remove_task(data)
        return
    root = steam_root(args.steam_root)
    if args.install_task:
        data.mkdir(parents=True, exist_ok=True)
        install_task(args, root, data)
        return
    if gui and not ask("是否运行今天的壁纸订阅检查？确认运行后，脚本可向 Steam 官方查询条目 ID、作者公开资料和缩略图。随后会询问是否覆盖备份。", True):
        return
    with run_lock(data):
        recover(data)
        old = read_state(data)
        sub_path, subs = subscriptions(root, args.subscriptions)
        events = log_events(root)
        manual = set(args.mark_manual or [])
        if manual:
            if not old:
                raise ValueError("没有备份可供标记")
            prior_ids = set().union(*(set(old[g]) for g in ("active", "pending", "invalid")))
            if any(not i.isdigit() or i not in prior_ids or i in subs for i in manual):
                raise ValueError("只能标记备份中存在且当前未订阅的数字 ID")
        summary = local_summary(root, subs, old)
        if not gui:
            print(f"订阅来源 {sub_path}\n{summary}")
        online = False
        if not manual:
            if args.offline:
                online = False
            elif args.online or gui:
                online = True
            else:
                online = ask("是否向 Steam 官方发送条目 ID 并查询作者公开资料和缩略图？用于核实疑似失效", False)
        warnings = []
        warn = warnings.append
        prior_ids = set().union(*(set(old[g]) for g in ("active", "pending", "invalid"))) if old else set()
        details = public_details((set(subs) | prior_ids) - manual, warn) if online else {}
        authors = dict(old.get("authors", {})) if old else {}
        retry_at = old.get("author_retry_at", 0) if old else 0
        if online:
            authors, retry_at = resolve_authors({str(v.get("creator") or "") for v in details.values()}, authors, warn, retry_at)
        # Build the comparison without downloading any new thumbnails until the backup is approved.
        preview_details = {i: {k: v for k, v in entry.items() if k != "preview_url"} for i, entry in details.items()}
        state, thumbs, changes = build(root, subs, old, preview_details, authors, events, data / "backup", warn, manual, False)
        comparison = summary + "\n\n" + classification_summary(state, changes)
        if warnings:
            comparison += f"\n查询提示 {len(warnings)} 条，失败不视为失效"
            if not gui:
                for text in warnings[:5]:
                    print(text)
        if old is None:
            say(comparison + "\n\n首次运行，将默认建立备份。", gui)
        else:
            if not ask(comparison + "\n\n是否覆盖备份？" + ("将补充公开缩略图。" if online else "本次仅使用本地资料。"), gui):
                say("已取消覆盖，原备份保持不变。", gui)
                return
        # Fetch or compact thumbnails only after approval.
        state, thumbs, changes = build(root, subs, old, details, authors, events, data / "backup", warn, manual)
        state["author_retry_at"] = retry_at
        commit(data, state, thumbs, changes)
        result = (classification_summary(state, changes) + "\n"
                  + "备份占用 " + display_size(size_bytes(data / "backup")) + "\n"
                  + "数据目录总占用 " + display_size(size_bytes(data)) + "\n"
                  + f"作者名称已知 {sum(bool(v.get('author')) for v in state['active'].values())}"
                  + f"/{len(state['active'])} 项")
        if warnings:
            result += f"\n有 {len(warnings)} 条查询提示，未核实条目不会因网络错误判为失效。"
        say(result + f"\n备份位置 {data / 'backup'}", gui)


def main():
    try:
        config = settings()
    except (OSError, ValueError) as exc:
        print(f"读取 settings.json 失败 {exc}", file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description="Wallpaper Engine 订阅备份与失效监测")
    parser.add_argument("--steam-root", default=config.get("steam_root"), help="Steam 安装目录")
    parser.add_argument("--subscriptions", help="指定账号的 431960_subscriptions.vdf")
    parser.add_argument("--data-dir", default=config.get("backup_dir", str(HERE / "数据")), help="备份数据目录")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--online", action="store_true", help="明确允许查询 Steam 公开资料")
    mode.add_argument("--offline", action="store_true", help="仅使用本地资料")
    mode.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--install-task", action="store_true", help="安装每日弹窗任务")
    mode.add_argument("--remove-task", action="store_true", help="删除本工具的每日任务")
    parser.add_argument("--time", default="09:00", help="每日提醒时间，默认 09:00")
    parser.add_argument("--mark-manual", nargs="+", metavar="ID", help="将确认由本人取消的条目移出备份")
    args = parser.parse_args()
    if args.scheduled and args.mark_manual:
        parser.error("计划任务不能标记手动取消")
    try:
        run(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        text = f"运行失败，未能完成操作。\n{exc}"
        if args.scheduled and os.name == "nt":
            message(text, "壁纸订阅监测")
        else:
            print(text, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
