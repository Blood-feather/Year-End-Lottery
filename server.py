#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""年会抽奖软件 - 轻量级本地/云端部署版

使用方式:
    python server.py                      # 默认 http://0.0.0.0:8899
    python server.py --host 127.0.0.1     # 仅本机可访问
    python server.py --port 9527          # 修改端口
    python server.py --data data.json     # 指定数据文件

部署建议:
    离线本地: 运行后用大屏浏览器打开 http://127.0.0.1:8899/index.html
    云端/NAS: 绑定内网IP或 0.0.0.0，通过端口映射/Tailscale 对外提供服务
"""

import argparse, json, os, random, re, secrets, socket, sys, threading, uuid, webbrowser
from datetime import datetime

try:
    from flask import Flask, request, jsonify
except ImportError:
    sys.exit("缺少依赖，请先执行: pip install flask")


# ---------- 控制台输出容错（打包后重定向/无控制台时不因编码中断） ----------
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass


# ---------- 运行环境适配（源码模式 / 打包 exe 模式） ----------
FROZEN = getattr(sys, "frozen", False)
# 可写目录：exe 所在目录（程序目录），数据与网页文件写这里
BASE_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
# 只读资源目录：exe 内置资源解包目录
RES_DIR = getattr(sys, "_MEIPASS", BASE_DIR)

STATIC_FILES = ("index.html", "mobile.html", "results.html")


def prepare_static_dir():
    """网页文件优先用程序目录下的（可直接改样式），缺失则回退内置资源。"""
    if not FROZEN:
        return BASE_DIR
    for name in STATIC_FILES:
        dst = os.path.join(BASE_DIR, name)
        if os.path.exists(dst):
            continue
        src = os.path.join(RES_DIR, name)
        if os.path.exists(src):
            try:
                with open(src, "rb") as fi, open(dst, "wb") as fo:
                    fo.write(fi.read())
            except OSError:
                pass
    return BASE_DIR if os.path.exists(os.path.join(BASE_DIR, "index.html")) else RES_DIR


def prepare_data_file(path):
    """首次运行时释放内置示例数据，避免开箱无名单。"""
    if os.path.exists(path) or not FROZEN:
        return
    tpl = os.path.join(RES_DIR, "lottery_data.json")
    if os.path.exists(tpl):
        try:
            with open(tpl, "rb") as fi, open(path, "wb") as fo:
                fo.write(fi.read())
        except OSError:
            pass


DEFAULT_TITLE = "年会抽奖"

DEFAULT_PRIZES = [
    {"id": "prize_3", "level": "三等奖", "count": 30},
    {"id": "prize_2", "level": "二等奖", "count": 15},
    {"id": "prize_1", "level": "一等奖", "count": 5},
    {"id": "grand_prize", "level": "特等奖", "count": 1},
]


# ---------- 页面背景（大屏首页可自定义） ----------
BG_MODES = ("preset", "solid", "image")
BG_PRESETS = ("star", "festival", "royal", "emerald", "gold", "black", "paper", "dawn")
BG_IMAGE_MAX = 24000000   # 背景图 dataURL 字符上限（约 18MB 原图，按大屏投影保留原图质量）

# ---------- 抽奖音效与背景音乐（大屏首页） ----------
AUDIO_BGM_MAX = 12000000   # 背景音乐 dataURL 字符上限（约 8MB 音频）
AUDIO_DEFAULTS = {"roll": True, "win": True, "bgm": False, "volume": 70,
                  "bgm_data": "", "bgm_name": "", "bgm_loop": True}


def default_audio():
    return dict(AUDIO_DEFAULTS)


def normalize_audio(au):
    """把前端传来的音效配置收敛成安全、可存储的结构。"""
    if not isinstance(au, dict):
        return default_audio()
    out = default_audio()

    def _flag(key):
        val = au.get(key, out[key])
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    out["roll"] = _flag("roll")
    out["win"] = _flag("win")
    out["bgm"] = _flag("bgm")
    out["bgm_loop"] = _flag("bgm_loop")
    try:
        vol = int(au.get("volume", out["volume"]))
    except Exception:
        vol = out["volume"]
    out["volume"] = max(0, min(100, vol))
    name = str(au.get("bgm_name") or "").strip()[:80]
    data = str(au.get("bgm_data") or "").strip()
    if data and (not data.startswith("data:audio/") or len(data) > AUDIO_BGM_MAX):
        data = ""
    if not data:
        name = ""
        out["bgm"] = False
    out["bgm_name"] = name
    out["bgm_data"] = data
    return out


def normalize_background(bg):
    """把前端传来的背景配置收敛成安全、可存储的结构。"""
    if not isinstance(bg, dict):
        return {"mode": "preset", "preset": "star", "color": "", "image": "", "dim": 0}
    mode = str(bg.get("mode") or "preset").strip().lower()
    if mode not in BG_MODES:
        mode = "preset"
    preset = str(bg.get("preset") or "star").strip().lower()
    if preset not in BG_PRESETS:
        preset = "star"
    color = str(bg.get("color") or "").strip()
    if not re.match(r"^#[0-9a-fA-F]{6}$", color):
        color = ""
    image = str(bg.get("image") or "").strip()
    if image and (not image.startswith("data:image/") or len(image) > BG_IMAGE_MAX):
        image = ""
    try:
        dim = int(bg.get("dim") or 0)
    except Exception:
        dim = 0
    dim = max(0, min(90, dim))
    if mode == "image" and not image:
        mode = "preset"
    if mode == "solid" and not color:
        mode = "preset"
    return {"mode": mode, "preset": preset, "color": color, "image": image, "dim": dim}


def generate_pin():
    """生成 6 位数字随机口令（仅在用户主动要求随机口令时使用）。"""
    return f"{secrets.randbelow(1000000):06d}"


def make_data():
    return {
        "participants": [],
        "drawn_ids": [],
        "results": [],
        "prizes": [dict(p) for p in DEFAULT_PRIZES],
        "settings": {"allow_repeat": False, "title": DEFAULT_TITLE, "audio": default_audio()},
        "admin_pin": "",          # 首次启动不预置口令，由用户在首屏引导里自己设置
        "first_run": True
    }


class LotteryApp:
    def __init__(self, static_dir=None):
        self.app = Flask(__name__, static_folder=static_dir or prepare_static_dir(), static_url_path="")
        # 页面背景图以 dataURL 形式提交，放宽请求体上限（16MB）
        self.app.config["MAX_CONTENT_LENGTH"] = 96 * 1024 * 1024
        self.app.data_file = os.path.join(BASE_DIR, "lottery_data.json")
        self.app.running = False
        self.app.current_prize = None
        self._load(self.app)
        # 管理口令：老数据没有该字段时不自动生成随机口令（用户不知道会把自己锁在外面），
        # 统一置空并标记为未初始化，由首页首次引导让用户与奖项一起设置。
        if not str(self.app.data.get("admin_pin") or "").strip():
            self.app.data["admin_pin"] = ""
            self.app.data["first_run"] = True
            self._save(self.app)
        self._register_routes()

    # ---------- 数据持久化 ----------
    @staticmethod
    def _load(a):
        if os.path.exists(a.data_file):
            with open(a.data_file, encoding="utf-8") as f:
                a.data = json.load(f)
            a.data.setdefault("participants", [])
            a.data.setdefault("drawn_ids", [])
            a.data.setdefault("results", [])
            a.data.setdefault("settings", {"allow_repeat": False})
            if not isinstance(a.data.get("settings"), dict):
                a.data["settings"] = {"allow_repeat": False}
            a.data["settings"].setdefault("allow_repeat", False)
            a.data["settings"].setdefault("title", DEFAULT_TITLE)
            a.data["settings"].setdefault("audio", default_audio())
            a.data.setdefault("first_run", False)
            if not a.data.get("prizes"):
                a.data["prizes"] = [dict(p) for p in DEFAULT_PRIZES]
        else:
            a.data = make_data()

    @staticmethod
    def _save(a):
        with open(a.data_file, "w", encoding="utf-8") as f:
            json.dump(a.data, f, ensure_ascii=False, indent=2)

    # ---------- 管理口令校验 ----------
    def _pin_required(self):
        return bool(str(self.app.data.get("admin_pin") or "").strip())

    def _guard(self):
        """抽奖/重置/奖项/设置/名单维护等写操作，必须携带正确的管理口令。"""
        a = self.app
        pin = str(a.data.get("admin_pin") or "").strip()
        if not pin:
            return None
        # 首次启动引导阶段（尚未完成初始化）放行，便于在第一屏同时设置管理口令与奖项；
        # 用户保存设置后 first_run 置为 False，鉴权立即恢复正常。
        if bool(a.data.get("first_run")):
            return None
        got = str(request.headers.get("X-Admin-Pin") or "").strip()
        if got == pin:
            return None
        return jsonify({"error": "需要管理口令", "need_pin": True}), 401

    # ---------- 地址探测 ----------
    def get_available_addresses(self):
        addresses = []
        port = getattr(self.app, "_bind_port", 8899) or 8899
        addresses.append((f"http://127.0.0.1:{port}", "本机回环"))
        try:
            hostname = socket.gethostname()
            ip = socket.gethostbyname(hostname)
            if ip != "127.0.0.1" and not any(ip in x for x in addresses):
                addresses.append((f"http://{ip}:{port}", f"{hostname} ({ip})"))
        except Exception:
            pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(('8.8.8.8', 80))
            local_ip = s.getsockname()[0]
            s.close()
            if local_ip != "127.0.0.1" and not any(local_ip in x for x in addresses):
                addresses.append((f"http://{local_ip}:{port}", f"局域网 ({local_ip})"))
        except Exception:
            pass
        return addresses

    # ---------- 业务逻辑 ----------
    def _available_participants(self):
        return [p for p in self.app.data["participants"] if p["id"] not in self.app.data["drawn_ids"]]

    def _start_draw(self, prize_id):
        a = self.app
        prize = next((p for p in a.data["prizes"] if p["id"] == prize_id), None)
        if not prize:
            return jsonify({"error": "奖项不存在"}), 404
        # 该奖项已抽满则锁定，只能查看中奖名单
        drawn_of_prize = sum(1 for r in a.data["results"] if r["prize_id"] == prize_id)
        if drawn_of_prize >= int(prize.get("count", 1)):
            return jsonify({
                "error": f"{prize['level']} 已抽完（{drawn_of_prize}/{prize['count']}），不能再抽，可查看中奖名单",
                "finished": True,
                "prize_id": prize_id,
            }), 400
        available = self._available_participants()
        if not available:
            return jsonify({"error": "没有可抽取的参与者"}), 400
        if len(available) < int(prize.get("count", 1)):
            return jsonify({"error": f"{prize['level']} 需要 {prize['count']} 人，当前仅剩 {len(available)} 人"}), 400
        a.current_prize = prize_id
        a.running = True
        return jsonify({"status": "running", "prize": prize, "available": len(available)})

    def _stop_draw(self):
        a = self.app
        if not a.running:
            return jsonify({"winners": [], "message": "当前未在抽奖"})
        a.running = False
        prize = next((p for p in a.data["prizes"] if p["id"] == a.current_prize), None)
        if not prize:
            return jsonify({"winners": [], "message": "奖项已被删除"})
        need = min(int(prize.get("count", 1)), len(self._available_participants()))
        winners = random.sample(self._available_participants(), need)
        for w in winners:
            a.data["drawn_ids"].append(w["id"])
            a.data["results"].append({
                "prize_id": prize["id"],
                "prize_level": prize["level"],
                "participant_id": w["id"],
                "timestamp": str(datetime.now()),
            })
        self._save(a)
        return jsonify({
            "winners": [{"name": w["name"], "dept": w.get("department", ""), "id": w["id"]} for w in winners],
            "prize": prize
        })

    # ---------- 路由 ----------
    def _register_routes(self):
        a = self.app

        @a.route("/api/participants", methods=["GET"])
        def participants_get():
            return jsonify(a.data["participants"])

        @a.route("/api/participants", methods=["POST"])
        def participants_add():
            g = self._guard()
            if g:
                return g
            body = request.json or {}
            items = body.get("items", [])
            if not isinstance(items, list):
                return jsonify({"error": "items 必须是数组"}), 400
            start = len(a.data["participants"])
            added = 0
            for idx, p in enumerate(items):
                name = str(p.get("name", "")).strip()
                if not name:
                    continue
                a.data["participants"].append({
                    "id": f"P{start + idx + 1}",
                    "name": name,
                    "department": str(p.get("department", "")).strip(),
                })
                added += 1
            self._save(a)
            return jsonify({"added": added, "total": len(a.data["participants"])})

        @a.route("/api/participants/<pid>", methods=["DELETE"])
        def participant_delete(pid):
            g = self._guard()
            if g:
                return g
            a.data["participants"] = [p for p in a.data["participants"] if p["id"] != pid]
            self._save(a)
            return jsonify({"ok": True})

        @a.route("/api/participants/register", methods=["POST"])
        def register():
            body = request.json or {}
            name = str(body.get("name", "")).strip()
            dept = str(body.get("department", "")).strip()
            if not name:
                return jsonify({"error": "姓名不能为空"}), 400
            if any(p["name"] == name and p.get("department", "") == dept for p in a.data["participants"]):
                return jsonify({"error": "该姓名已报名，请勿重复提交"}), 400
            pid = f"P{len(a.data['participants']) + 1}"
            a.data["participants"].append({"id": pid, "name": name, "department": dept})
            self._save(a)
            return jsonify({"ok": True, "message": f"{name} 报名成功", "total": len(a.data["participants"])})

        @a.route("/api/participants/by-id/<pid>", methods=["GET"])
        def participant_by_id(pid):
            for p in a.data["participants"]:
                if p["id"] == pid:
                    return jsonify(p)
            return jsonify({"error": "not found"}), 404

        # ---------- 管理口令登录 ----------
        @a.route("/api/auth", methods=["POST"])
        def auth_check():
            body = request.json or {}
            if not self._pin_required():
                return jsonify({"ok": True, "pin_required": False})
            pin = str(body.get("pin") or "").strip()
            if pin == str(a.data.get("admin_pin") or "").strip():
                return jsonify({"ok": True, "pin_required": True})
            return jsonify({"error": "口令不正确", "need_pin": True}), 401

        # ---------- 首次启动引导 ----------
        @a.route("/api/config", methods=["GET"])
        def config_get():
            return jsonify({
                "first_run": bool(a.data.get("first_run")),
                "participant_count": len(a.data.get("participants", [])),
                "result_count": len(a.data.get("results", [])),
                "title": (a.data.get("settings") or {}).get("title") or DEFAULT_TITLE,
                "pin_required": self._pin_required(),
                # 仅首次引导阶段回显当前口令，方便用户在首屏内确认/修改；
                # 初始化完成后不再返回任何口令信息。
                "pin_preview": (str(a.data.get("admin_pin") or "") if bool(a.data.get("first_run")) else ""),
                "background": normalize_background((a.data.get("settings") or {}).get("background")),
                "audio": normalize_audio((a.data.get("settings") or {}).get("audio")),
                "prizes": [dict(p) for p in a.data.get("prizes", [])]
            })

        @a.route("/api/config", methods=["POST"])
        def config_set():
            g = self._guard()
            if g:
                return g
            body = request.json or {}
            changed = False
            if "first_run" in body:
                a.data["first_run"] = bool(body.get("first_run"))
                changed = True
            if "title" in body:
                title = str(body.get("title") or "").strip()[:40] or DEFAULT_TITLE
                if not isinstance(a.data.get("settings"), dict):
                    a.data["settings"] = {"allow_repeat": False}
                a.data["settings"]["title"] = title
                changed = True
            if "admin_pin" in body:
                new_pin = str(body.get("admin_pin") or "").strip()
                if new_pin:
                    if not (4 <= len(new_pin) <= 20):
                        return jsonify({"error": "管理口令长度需为 4-20 位"}), 400
                    a.data["admin_pin"] = new_pin
                    changed = True
            if "audio" in body:
                if not isinstance(a.data.get("settings"), dict):
                    a.data["settings"] = {"allow_repeat": False}
                a.data["settings"]["audio"] = normalize_audio(body.get("audio"))
                changed = True
            if "background" in body:
                if not isinstance(a.data.get("settings"), dict):
                    a.data["settings"] = {"allow_repeat": False}
                a.data["settings"]["background"] = normalize_background(body.get("background"))
                changed = True
            if changed:
                self._save(a)
            return jsonify({
                "ok": True,
                "first_run": bool(a.data.get("first_run")),
                "title": (a.data.get("settings") or {}).get("title") or DEFAULT_TITLE,
                "background": normalize_background((a.data.get("settings") or {}).get("background")),
                "audio": normalize_audio((a.data.get("settings") or {}).get("audio"))
            })

        # ---------- 奖项管理 ----------
        @a.route("/api/prizes", methods=["GET"])
        def prizes_get():
            drawn_stats = {}
            for r in a.data["results"]:
                drawn_stats[r["prize_id"]] = drawn_stats.get(r["prize_id"], 0) + 1
            result = []
            for i, p in enumerate(a.data["prizes"]):
                item = dict(p)
                item["order"] = i + 1
                item["drawn"] = drawn_stats.get(p["id"], 0)
                result.append(item)
            return jsonify(result)

        @a.route("/api/prizes", methods=["POST"])
        def prizes_save():
            g = self._guard()
            if g:
                return g
            body = request.json or {}
            items = body.get("prizes")
            if not isinstance(items, list) or not items:
                return jsonify({"error": "奖项列表不能为空"}), 400
            seen_ids = set()
            cleaned = []
            for idx, p in enumerate(items):
                level = str(p.get("level", "")).strip()
                if not level:
                    return jsonify({"error": f"第 {idx + 1} 个奖项名称不能为空"}), 400
                try:
                    count = int(p.get("count", 0))
                except (TypeError, ValueError):
                    return jsonify({"error": f"「{level}」人数必须为整数"}), 400
                if count < 1:
                    return jsonify({"error": f"「{level}」人数至少为 1"}), 400
                pid = str(p.get("id") or "").strip()
                if not pid or pid in seen_ids:
                    pid = f"prize_{uuid.uuid4().hex[:8]}"
                seen_ids.add(pid)
                cleaned.append({"id": pid, "level": level, "count": count})
            a.data["prizes"] = cleaned
            a.data["first_run"] = False
            self._save(a)
            return jsonify({"ok": True, "prizes": cleaned})

        @a.route("/api/prizes/reset", methods=["POST"])
        def prizes_reset():
            g = self._guard()
            if g:
                return g
            a.data["prizes"] = [dict(p) for p in DEFAULT_PRIZES]
            self._save(a)
            return jsonify({"ok": True, "prizes": a.data["prizes"]})

        @a.route("/api/prizes/<prize_id>", methods=["DELETE"])
        def prize_delete(prize_id):
            g = self._guard()
            if g:
                return g
            before = len(a.data["prizes"])
            a.data["prizes"] = [p for p in a.data["prizes"] if p["id"] != prize_id]
            if len(a.data["prizes"]) == before:
                return jsonify({"error": "奖项不存在"}), 404
            self._save(a)
            return jsonify({"ok": True})

        # ---------- 抽奖 ----------
        @a.route("/api/draw/<prize_id>", methods=["POST"])
        def draw(prize_id):
            g = self._guard()
            if g:
                return g
            return self._start_draw(prize_id)

        @a.route("/api/draw/stop", methods=["POST"])
        def draw_stop():
            g = self._guard()
            if g:
                return g
            return self._stop_draw()

        @a.route("/", methods=["GET"])
        def home():
            return a.send_static_file("index.html")

        @a.route("/api/results", methods=["GET"])
        def results_get():
            return jsonify(a.data["results"])

        @a.route("/api/status", methods=["GET"])
        def status():
            return jsonify({
                "total_participants": len(a.data["participants"]),
                "drawn_count": len(a.data["drawn_ids"]),
                "available_count": len(self._available_participants()),
                "is_running": a.running,
                "current_prize": a.current_prize,
                "prize_count": len(a.data["prizes"]),
                "pin_required": self._pin_required(),
                "addresses": self.get_available_addresses(),
            })

        @a.route("/api/reset", methods=["POST"])
        def reset():
            g = self._guard()
            if g:
                return g
            body = request.json or {}
            keep = body.get("keep_participants", True)
            keep_prizes = body.get("keep_prizes", True)
            participants = a.data["participants"] if keep else []
            prizes = a.data["prizes"] if keep_prizes else [dict(p) for p in DEFAULT_PRIZES]
            a.data = {
                "participants": participants,
                "drawn_ids": [],
                "results": [],
                "prizes": prizes,
                "settings": a.data.get("settings", {"allow_repeat": False}),
                # 重置抽奖只清抽奖记录，不能连管理口令和初始化标记一起清掉，
                # 否则点一次“重置抽奖”口令就丢了，控制台会重新裸奔。
                "admin_pin": str(a.data.get("admin_pin") or ""),
                "first_run": bool(a.data.get("first_run")),
            }
            a.running = False
            a.current_prize = None
            self._save(a)
            return jsonify({"ok": True, "message": "抽奖记录已重置"})

    # ---------- 启动 ----------
    def run(self, port=8899, host="0.0.0.0", open_browser=True):
        self.app._bind_port = port
        addrs = self.get_available_addresses()
        base = addrs[0][0] if addrs else f"http://127.0.0.1:{port}"
        print("=" * 60)
        print("  年会抽奖软件 v2.0")
        print("=" * 60)
        for addr, desc in addrs:
            print(f"  [{desc}] {addr}")
        print("-" * 60)
        print(f"  大屏访问: {base}/index.html")
        print(f"  手机报名: {base}/mobile.html")
        print(f"  中奖名单: {base}/results.html")
        print(f"  数据文件: {self.app.data_file}")
        if str(self.app.data.get("admin_pin") or "").strip():
            print(f"  管理口令: {self.app.data.get('admin_pin')}   ← 大屏进入/改设置/抽奖需要输入（可在设置里修改）")
        else:
            print("  管理口令: 尚未设置   ← 打开首页后按首次引导与奖项一起设置")
        print("-" * 60)
        print("  请确保手机与电脑在同一网络下 | Ctrl+C 停止服务")
        print("=" * 60)
        if open_browser:
            try:
                threading.Timer(1.0, lambda: webbrowser.open(f"{base}/")).start()
            except Exception:
                pass
        try:
            self.app.run(host=host, port=port, threaded=True)
        except KeyboardInterrupt:
            print("\n服务已停止")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="年会抽奖软件")
    parser.add_argument("--port", type=int, default=8899, help="端口号（默认 8899）")
    parser.add_argument("--host", default="0.0.0.0", help="绑定主机地址（默认 0.0.0.0）")
    parser.add_argument("--data", default=os.path.join(BASE_DIR, "lottery_data.json"), help="数据文件路径")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args()

    prepare_data_file(args.data)
    instance = LotteryApp()
    instance.app.data_file = args.data
    LotteryApp._load(instance.app)
    # 未设置口令时不自动生成随机口令（用户不知道会把自己锁在外面），
    # 交由首页首次引导与奖项一起设置。
    if not str(instance.app.data.get("admin_pin") or "").strip():
        instance.app.data["admin_pin"] = ""
        instance.app.data["first_run"] = True
        LotteryApp._save(instance.app)
    instance.run(port=args.port, host=args.host, open_browser=not args.no_browser)
