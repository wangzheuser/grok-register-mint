# -*- coding: utf-8 -*-
"""
配置界面：可视化编辑 config.json 的全部配置，保存后可一键启动注册。
作者: wangqiupei

设计（KISS / 单一职责）：
  - 字段元数据集中在 FIELD_META：每项声明「键 / 中文说明 / 控件类型 / 可选值」，
    界面完全由元数据驱动生成，新增配置项只需在这里加一行，不改渲染逻辑（DRY）。
  - 控件按值类型选择：bool→开关，枚举→下拉，数字/文本→输入框。
  - 读现有 config.json（缺失键用 app.DEFAULT_CONFIG 补齐），保存时合并写回，
    不丢用户手动加的额外键。
  - 「保存并启动注册」用子进程跑 register_cli.py，参数取自配置里的
    register_count / register_threads，与命令行入口保持一致。

启动：uv run python -m grok_register.config_gui
"""

import os
import sys
import json
import subprocess
import tkinter as tk
from tkinter import ttk, messagebox

from grok_register.app import DEFAULT_CONFIG
from grok_register.paths import PROJECT_ROOT, CONFIG_FILE

# ── 控件类型 ──────────────────────────────────────────────────────
BOOL = "bool"      # 开关
ENUM = "enum"      # 下拉
INT = "int"        # 整数输入
FLOAT = "float"    # 小数输入
TEXT = "text"      # 文本输入

# 枚举可选值（取自 app.py 里各字段的实际判定逻辑）
EMAIL_PROVIDERS = ["tempmail_lol", "mailtm", "dropmail", "guerrillamail",
                   "inboxes", "duckmail", "yyds", "cloudflare"]
CF_AUTH_MODES = ["none", "query-key", "bearer", "x-api-key", "x-admin-auth"]
YYDS_SELECTION = ["random", "sequential"]

# 字段元数据：(键, 中文说明, 控件类型, 枚举可选值或 None, 分组)
# 分组仅用于界面分区，便于阅读。
FIELD_META = [
    # ── 邮箱渠道 ──
    ("email_provider", "邮箱服务商：决定用哪个渠道收验证码。前 5 个为免配置临时邮箱，直接可用", ENUM, EMAIL_PROVIDERS, "邮箱渠道"),
    ("max_mail_retry", "单个账号收码失败时，自动更换邮箱重试的最大次数", INT, None, "邮箱渠道"),
    ("code_poll_timeout", "等待验证码的超时秒数，超过即更换邮箱（inboxes 收信慢，建议 ≥120）", INT, None, "邮箱渠道"),
    ("code_poll_interval", "轮询邮箱拉取验证码的间隔秒数", INT, None, "邮箱渠道"),
    ("duckmail_api_key", "DuckMail 渠道的 API Key（仅 email_provider=duckmail 时需要）", TEXT, None, "邮箱渠道"),

    # ── YYDS 邮箱（仅 provider=yyds 时用）──
    ("yyds_preferred_domains", "YYDS 优先使用的域名，逗号分隔（留空=不限）", TEXT, None, "YYDS 邮箱"),
    ("yyds_blocked_domains", "YYDS 屏蔽的域名，逗号分隔", TEXT, None, "YYDS 邮箱"),
    ("yyds_domain_selection", "YYDS 域名选择方式：random=随机，sequential=顺序取第一个", ENUM, YYDS_SELECTION, "YYDS 邮箱"),

    # ── Cloudflare 邮箱（仅 provider=cloudflare 时用）──
    ("cloudflare_api_base", "Cloudflare 临时邮箱服务的 API 根地址", TEXT, None, "Cloudflare 邮箱"),
    ("cloudflare_api_key", "Cloudflare 邮箱 API 的密钥", TEXT, None, "Cloudflare 邮箱"),
    ("cloudflare_auth_mode", "Cloudflare API 认证方式：none 或指定 header/query 传 key 的形式", ENUM, CF_AUTH_MODES, "Cloudflare 邮箱"),
    ("cloudflare_path_domains", "Cloudflare 取域名列表的接口路径", TEXT, None, "Cloudflare 邮箱"),
    ("cloudflare_path_accounts", "Cloudflare 建箱接口路径", TEXT, None, "Cloudflare 邮箱"),
    ("cloudflare_path_token", "Cloudflare 取邮箱 token 接口路径", TEXT, None, "Cloudflare 邮箱"),
    ("cloudflare_path_messages", "Cloudflare 拉邮件接口路径", TEXT, None, "Cloudflare 邮箱"),

    # ── 网络代理 ──
    ("proxy", "出网代理。支持 {uuid} 占位符（每次注册换出口 IP），如 http://node.{uuid}:admin2012@127.0.0.1:9200", TEXT, None, "网络代理"),
    ("user_agent", "浏览器 User-Agent 指纹", TEXT, None, "网络代理"),

    # ── 注册运行 ──
    ("register_count", "「保存并启动注册」时的目标注册数量", INT, None, "注册运行"),
    ("register_threads", "注册并发线程数（1-10）", INT, None, "注册运行"),
    ("thread_start_interval", "多线程时，各线程启动的间隔秒数（错峰，降低瞬时风控）", FLOAT, None, "注册运行"),
    ("enable_nsfw", "注册成功后自动为账号开启 NSFW（成人内容）权限", BOOL, None, "注册运行"),

    # ── grok2api 令牌池 ──
    ("grok2api_auto_add_local", "注册成功后，自动把 SSO 令牌写入本地 grok2api 令牌池", BOOL, None, "grok2api 令牌池"),
    ("grok2api_local_token_file", "本地令牌池文件路径（留空=用项目默认 token.json）", TEXT, None, "grok2api 令牌池"),
    ("grok2api_pool_name", "令牌写入的池名称（如 ssoBasic）", TEXT, None, "grok2api 令牌池"),
    ("grok2api_auto_add_remote", "注册成功后，自动把令牌推送到远端 grok2api 池", BOOL, None, "grok2api 令牌池"),
    ("grok2api_remote_base", "远端 grok2api 服务地址", TEXT, None, "grok2api 令牌池"),
    ("grok2api_remote_app_key", "远端 grok2api 推送鉴权 key", TEXT, None, "grok2api 令牌池"),

    # ── CPA 导出 / mint ──
    ("cpa_export_enabled", "注册成功后是否导出 CPA（cli-chat-proxy）授权", BOOL, None, "CPA"),
    ("cpa_auth_dir", "CPA 授权文件输出目录", TEXT, None, "CPA"),
    ("cpa_base_url", "CPA 服务地址（免费 Grok 促销用 cli-chat-proxy）", TEXT, None, "CPA"),
    ("cpa_proxy", "CPA 相关请求单独使用的代理（留空=沿用全局 proxy）", TEXT, None, "CPA"),
    ("cpa_headless", "CPA mint 浏览器是否无头运行（后台无窗口）", BOOL, None, "CPA"),
    ("cpa_force_standalone", "CPA mint 是否强制用独立浏览器实例", BOOL, None, "CPA"),
    ("cpa_mint_timeout_sec", "CPA mint 单次超时秒数", INT, None, "CPA"),
    ("cpa_mint_required", "是否要求 CPA mint 必须成功（否则注册算失败）", BOOL, None, "CPA"),
    ("cpa_probe_after_write", "写完 CPA 授权后是否探测其有效性", BOOL, None, "CPA"),
    ("cpa_probe_chat", "CPA 探测时是否实际发一条 chat 请求验证", BOOL, None, "CPA"),
    ("cpa_mint_cookie_inject", "CPA mint 是否注入注册阶段的 cookie", BOOL, None, "CPA"),
    ("cpa_mint_browser_reuse", "CPA mint 是否复用浏览器实例（省资源）", BOOL, None, "CPA"),
    ("cpa_mint_browser_recycle_every", "CPA mint 浏览器复用多少次后完整回收", INT, None, "CPA"),
    ("cpa_copy_to_hotload", "是否把 CPA 授权复制到热加载目录", BOOL, None, "CPA"),
    ("cpa_hotload_dir", "CPA 热加载目录路径", TEXT, None, "CPA"),
    ("api_reverse_tools", "API 逆向工具相关配置（高级，一般留空）", TEXT, None, "CPA"),

    # ── sub2api 导出 ──
    ("sub2api_export_enabled", "是否导出 sub2api 账号文件", BOOL, None, "sub2api 导出"),
    ("sub2api_export_dir", "sub2api 单账号文件输出目录", TEXT, None, "sub2api 导出"),
    ("sub2api_combined_file", "sub2api 汇总文件路径", TEXT, None, "sub2api 导出"),

    # ── CPA 云上传 ──
    ("cpa_cloud_upload_enabled", "是否把 CPA 授权上传到云端管理服务", BOOL, None, "CPA 云上传"),
    ("cpa_cloud_api_base", "云端管理服务地址", TEXT, None, "CPA 云上传"),
    ("cpa_cloud_management_key", "云端管理鉴权 key", TEXT, None, "CPA 云上传"),
    ("cpa_cloud_upload_timeout", "云上传单次超时秒数", INT, None, "CPA 云上传"),
    ("cpa_cloud_upload_retries", "云上传失败重试次数", INT, None, "CPA 云上传"),
]

# 深色主题配色（与主界面一致）
BG = "#242424"
PANEL = "#2b2b2b"
FG = "#f2f2f2"
MUTED = "#9a9a9a"
ENTRY_BG = "#333333"
BTN_BG = "#3a3a3a"
ACCENT = "#4a6078"


def load_config():
    """读现有 config.json，缺失键用 DEFAULT_CONFIG 补齐。"""
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
                cfg.update(json.load(f))
        except Exception as exc:
            messagebox.showwarning("读取配置", f"config.json 读取失败，用默认值：{exc}")
    return cfg


class ConfigApp:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.vars = {}  # key -> tk 变量
        root.title("Grok Register Mint - 配置")
        root.configure(bg=BG)
        root.geometry("760x680")
        self._build()

    def _build(self):
        # 顶部说明
        header = tk.Label(
            self.root,
            text="编辑下方配置后点「保存」；或「保存并启动注册」直接开跑。灰色小字为字段说明。",
            bg=BG, fg=MUTED, anchor="w", justify="left", wraplength=720,
        )
        header.pack(fill="x", padx=12, pady=(10, 6))

        # 可滚动区域（50 个字段需滚动）
        container = tk.Frame(self.root, bg=BG)
        container.pack(fill="both", expand=True, padx=8, pady=4)
        canvas = tk.Canvas(container, bg=BG, highlightthickness=0)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        self.body = tk.Frame(canvas, bg=BG)
        self.body.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.create_window((0, 0), window=self.body, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        # 鼠标滚轮
        canvas.bind_all(
            "<MouseWheel>",
            lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"),
        )

        # 按分组渲染字段
        last_group = None
        for key, desc, kind, choices, group in FIELD_META:
            if group != last_group:
                self._group_title(group)
                last_group = group
            self._render_field(key, desc, kind, choices)

        # 底部按钮
        bar = tk.Frame(self.root, bg=PANEL)
        bar.pack(fill="x", side="bottom")
        tk.Button(bar, text="保存", command=self.on_save,
                  bg=BTN_BG, fg=FG, width=14, relief="flat").pack(
            side="left", padx=10, pady=10)
        tk.Button(bar, text="保存并启动注册", command=self.on_save_and_run,
                  bg=ACCENT, fg=FG, width=18, relief="flat").pack(
            side="left", padx=4, pady=10)
        self.status = tk.Label(bar, text="", bg=PANEL, fg=MUTED, anchor="e")
        self.status.pack(side="right", padx=12)

    def _group_title(self, title):
        tk.Label(self.body, text=f"◆ {title}", bg=BG, fg=ACCENT,
                 font=("", 11, "bold"), anchor="w").pack(
            fill="x", padx=6, pady=(14, 2))

    def _render_field(self, key, desc, kind, choices):
        row = tk.Frame(self.body, bg=BG)
        row.pack(fill="x", padx=10, pady=(2, 0))
        # 左侧：键名 + 控件
        top = tk.Frame(row, bg=BG)
        top.pack(fill="x")
        tk.Label(top, text=key, bg=BG, fg=FG, width=32, anchor="w").pack(side="left")
        value = self.cfg.get(key, DEFAULT_CONFIG.get(key, ""))

        if kind == BOOL:
            var = tk.BooleanVar(value=bool(value))
            tk.Checkbutton(top, variable=var, bg=BG, activebackground=BG,
                           selectcolor=ENTRY_BG).pack(side="left")
        elif kind == ENUM:
            var = tk.StringVar(value=str(value))
            om = ttk.Combobox(top, textvariable=var, values=choices,
                              state="readonly", width=26)
            om.pack(side="left")
        else:
            var = tk.StringVar(value="" if value is None else str(value))
            tk.Entry(top, textvariable=var, bg=ENTRY_BG, fg=FG,
                     insertbackground=FG, width=44, relief="flat").pack(side="left")

        self.vars[key] = (var, kind)
        # 下方：说明小字
        tk.Label(row, text=desc, bg=BG, fg=MUTED, anchor="w",
                 justify="left", wraplength=680, font=("", 8)).pack(
            fill="x", padx=(4, 0))

    def _collect(self):
        """从控件收集值并按类型转换；返回 (cfg_dict, error_or_None)。"""
        out = dict(self.cfg)  # 保留未在界面上的额外键
        for key, (var, kind) in self.vars.items():
            raw = var.get()
            if kind == BOOL:
                out[key] = bool(raw)
            elif kind == INT:
                s = str(raw).strip()
                if s == "":
                    out[key] = DEFAULT_CONFIG.get(key, 0)
                    continue
                try:
                    out[key] = int(s)
                except ValueError:
                    return None, f"字段「{key}」需要整数，当前值：{raw}"
            elif kind == FLOAT:
                s = str(raw).strip()
                if s == "":
                    out[key] = DEFAULT_CONFIG.get(key, 0.0)
                    continue
                try:
                    out[key] = float(s)
                except ValueError:
                    return None, f"字段「{key}」需要数字，当前值：{raw}"
            else:  # ENUM / TEXT
                out[key] = str(raw)
        return out, None

    def _save(self):
        cfg, err = self._collect()
        if err:
            messagebox.showerror("校验失败", err)
            return None
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=4, ensure_ascii=False)
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc))
            return None
        self.cfg = cfg
        self.status.config(text="已保存")
        return cfg

    def on_save(self):
        if self._save() is not None:
            messagebox.showinfo("配置", "配置已保存到 config.json")

    def on_save_and_run(self):
        cfg = self._save()
        if cfg is None:
            return
        count = int(cfg.get("register_count", 1) or 1)
        threads = int(cfg.get("register_threads", 1) or 1)
        if not messagebox.askyesno(
            "启动注册",
            f"将启动注册：数量={count} 线程={threads} 渠道={cfg.get('email_provider')}\n"
            "注册在独立终端窗口运行，关闭本窗口不影响注册。是否开始？",
        ):
            return
        # 用 --extra 追加，避免受历史已完成数影响，每次真正新注册 count 个。
        args = [sys.executable, "-u", os.path.join(PROJECT_ROOT, "register_cli.py"),
                "--extra", str(count), "--threads", str(threads)]
        try:
            # Windows 下开新控制台窗口，便于看注册日志且独立于本界面存活。
            creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            subprocess.Popen(args, cwd=str(PROJECT_ROOT), creationflags=creationflags)
            self.status.config(text="注册已启动")
        except Exception as exc:
            messagebox.showerror("启动失败", str(exc))


def main():
    root = tk.Tk()
    ConfigApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
