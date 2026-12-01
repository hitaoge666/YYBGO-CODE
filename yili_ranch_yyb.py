#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
活力伊利牧场（小程序 wx06af0ef532292cd3）—— 青龙面板脚本 · YYB 多账号版

动作：摇一摇 -> 签到 -> 喂食 -> 假分享x3 -> 积分>=50兑换抽奖 -> 抽奖 -> 查奖品

【YYB 配置（主模式）】
  青龙环境变量 YYB_SERVER，每行一个账号：
      http://yyb-go:8000@<账号ref1>
      http://yyb-go:8000@<账号ref2>
  若 YYB 开启了协议令牌，再配置（注意 YYB 官方适配模块用的是 YYB_API_KEY）：
      YYB_API_KEY=你的协议令牌

【凭据获取：YYB code -> 活动 access-token】
  脚本用 YYB 的 /wxapp/getCode 拿到 wx.login code（一次性），
  再调用伊利的“code 换登录态”接口拿到 access-token，最后跑活动任务。

  ★ 关键：code 换 access-token 的接口需要从小程序“重新登录”时抓包获得。
    抓包里现有的 access-token 是缓存登录态，看不到换取过程。
    拿到接口后，把它的 URL / 方法 / 请求体模板填到下面 LOGIN_EXCHANGE 配置里。

  如果暂时没抓到登录接口，可以先用手动模式：直接配置 access-token（见下方）。

【手动模式（回退）】
  环境变量 YILI_ACCESS_TOKENS，多个用 # 或换行分隔：
      token1#token2#token3
  抓包位置：msmarket.msx.digitalyili.com 任意请求的请求头 access-token。

依赖：requests
"""

import os
import sys
import time
import json
import requests

# ==================== 固定配置 ====================
APPID = "wx06af0ef532292cd3"          # 活力伊利小程序 AppID
GAME_BASE = "https://h5.fatangmedia.com/h5/26/10/gmranch"
MS_BASE = "https://msmarket.msx.digitalyili.com"
QQ_BASE = "https://zhls.qq.com"

REFERER = "https://servicewechat.com/%s/934/page-frame.html" % APPID
# 通用微信 UA（不含任何真实设备型号 / build 号，避免暴露设备指纹）
UA = (
    "Mozilla/5.0 (Linux; Android 13; Mobile; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/110.0.0.0 "
    "Mobile Safari/537.36 MicroMessenger/8.0.40.2420(0x28002833) "
    "WeChat/arm64 Weixin NetType/WIFI Language/zh_CN ABI/arm64 MiniProgramEnv/android"
)

EXCHANGE_THRESHOLD = 50   # 兑换抽奖所需积分
SHARE_TIMES = 3
SLEEP = 1.0

# ★★★ code 换 access-token 的接口配置 ★★★
# 从“退出登录后重新进入小程序”的抓包里补齐下面三项。
# 支持占位符：{code} 会被替换成 YYB 拿到的 wx.login code。
#
# 说明：抓包已确认的两个环节：
#   (a) zhls.qq.com/wxlogin/getOpenId?appid=..&js_code=<code>  -> openId
#   (b) msmarket.../developer/oauth2/buyer/authorize (需 access-token 头) -> authorization
#   目前缺的是最前面 “code -> access-token” 这一步（登录态缓存导致本次没抓到）。
# 预留的候选接口（脚本会依次尝试，直到拿到 access-token）：
LOGIN_EXCHANGE = [
    # 格式: (method, url, json_body_or_None, headers_extra)
    # ("POST", "https://msmarket.msx.digitalyili.com/gateway/api/auth/wx/login",
    #  {"code": "{code}"}, {}),
]


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def mask(value, keep=3):
    """脱敏：日志/通知里只保留前 keep 个字符，其余用 * 代替。"""
    s = str(value if value is not None else "")
    if len(s) <= keep:
        return "*" * len(s)
    return s[:keep] + "*" * min(len(s) - keep, 6)


# ==================== YYB 取码（对齐官方 yyb_compat.py） ====================
def yyb_accounts():
    out = []
    for raw in os.getenv("YYB_SERVER", "").splitlines():
        v = raw.strip()
        if not v or "@" not in v or v == "[object Object]":
            continue
        endpoint, ref = (p.strip() for p in v.rsplit("@", 1))
        if endpoint and ref:
            if not endpoint.startswith(("http://", "https://")):
                endpoint = "http://" + endpoint
            out.append((endpoint.rstrip("/"), ref))
    return out


def yyb_get_code(endpoint, ref):
    headers = {}
    key = os.getenv("YYB_API_KEY", "").strip()
    if key:
        headers["Authorization"] = "Bearer " + key
    resp = requests.post(
        endpoint + "/wxapp/getCode",
        json={"ref": ref, "app_id": APPID},
        headers=headers,
        timeout=float(os.getenv("YYB_REQUEST_TIMEOUT", "30")),
    )
    try:
        body = resp.json()
    except ValueError:
        raise RuntimeError("YYB 返回非 JSON: %s" % resp.text[:200])
    if resp.status_code >= 400:
        raise RuntimeError("YYB HTTP %s: %s" % (resp.status_code, str(body)[:200]))
    code = _find_code(body)
    if not code:
        raise RuntimeError("YYB 未返回 code: %s" % json.dumps(body, ensure_ascii=False)[:300])
    return code


def _find_code(value):
    if isinstance(value, dict):
        for k in ("wx_code", "login_code"):
            c = value.get(k)
            if isinstance(c, str) and c and c not in {"invalid", "null"}:
                return c
        for child in value.values():
            found = _find_code(child)
            if found:
                return found
        c = value.get("code")
        if isinstance(c, str) and c and c not in {"invalid", "null"}:
            return c
    elif isinstance(value, list):
        for child in value:
            found = _find_code(child)
            if found:
                return found
    return None


# ==================== code -> access-token ====================
def exchange_code_for_token(code):
    """用 wx.login code 换取 msmarket access-token。
    优先尝试 LOGIN_EXCHANGE 中配置的接口；都没配置则返回 None（走手动 token）。"""
    for method, url, body, extra in LOGIN_EXCHANGE:
        try:
            payload = None
            if body is not None:
                payload = {k: (v.replace("{code}", code) if isinstance(v, str) else v)
                           for k, v in body.items()}
            h = {"Content-Type": "application/json", "Referer": REFERER, "User-Agent": UA}
            h.update(extra or {})
            r = requests.request(method, url, json=payload, headers=h, timeout=20)
            data = r.json()
            token = _find_access_token(data)
            if token:
                log("  code 换 access-token 成功（%s）" % url.split("/")[-1])
                return token
            log("  code 换 token 未取到（%s），响应字段: %s" % (url.split("/")[-1], list(data.keys())[:8] if isinstance(data, dict) else type(data).__name__))
        except Exception as e:
            log("  code 换 token 异常（%s）: %s" % (url, e))
    return None


def _find_access_token(obj):
    if isinstance(obj, dict):
        for k in ("access-token", "access_token", "accessToken", "token"):
            v = obj.get(k)
            if isinstance(v, str) and len(v) > 40:
                return v
        for v in obj.values():
            found = _find_access_token(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_access_token(v)
            if found:
                return found
    return None


# ==================== 活动接口 ====================
def game_headers():
    return {
        "content-type": "application/json",
        "charset": "utf-8",
        "Referer": REFERER,
        "User-Agent": UA,
    }


def oauth(access_token, sid=""):
    """用 access-token 换游戏的 openid + token。"""
    h = game_headers()
    h["access-token"] = access_token
    # 1) 拿 authorization
    r = requests.get(
        MS_BASE + "/developer/oauth2/buyer/authorize",
        params={"app_key": "zd63fab9e0f4ad5b04"},
        headers=h, timeout=20,
    )
    d = r.json()
    if not d.get("success") or not d.get("data"):
        raise RuntimeError("authorize 失败: %s" % json.dumps(d, ensure_ascii=False)[:200])
    authorization = d["data"]

    # 2) 换游戏 token
    r2 = requests.get(
        GAME_BASE + "/oauth.do",
        params={"authorization": authorization, "sid": sid},
        headers=game_headers(), timeout=20,
    )
    d2 = r2.json()
    if d2.get("errcode") != 1 or not d2.get("data"):
        raise RuntimeError("oauth.do 失败: %s" % json.dumps(d2, ensure_ascii=False)[:200])
    return d2["data"]


class RanchClient:
    def __init__(self, openid, token):
        self.openid = openid
        self.token = token
        self.score = None

    def call(self, action):
        url = "%s/%s.do" % (GAME_BASE, action)
        params = {"openid": self.openid, "token": self.token}
        for attempt in range(3):
            try:
                r = requests.get(url, params=params, headers=game_headers(), timeout=20)
                d = r.json()
                data = d.get("data")
                if isinstance(data, dict) and "score" in data:
                    self.score = data["score"]
                return d
            except Exception as e:
                if attempt == 2:
                    return {"errcode": -99, "msg": str(e)}
                time.sleep(1.5 + attempt)

    def run(self):
        results = []
        def step(name, action):
            d = self.call(action)
            results.append((name, d))
            time.sleep(SLEEP)
            return d

        step("摇一摇", "shake")
        step("签到", "sign")
        step("喂食", "feed")
        for i in range(SHARE_TIMES):
            step("假分享%d/%d" % (i + 1, SHARE_TIMES), "share")

        exchanged = 0
        if self.score is not None and self.score >= EXCHANGE_THRESHOLD:
            d = step("兑换抽奖机会", "excdtimes")
            if d.get("errcode") == 1:
                exchanged += 1
                for j in range(5):
                    dr = step("抽奖%d" % (j + 1), "draw")
                    if dr.get("errcode") != 1:
                        break
        step("查看奖品", "myprizes")
        return results, exchanged


def manual_tokens():
    """从环境变量读取 access-token；凭据一律外部注入，脚本内不含任何账号信息。"""
    raw = os.getenv("YILI_ACCESS_TOKENS", "").strip()
    return [x.strip() for x in raw.replace("\n", "#").split("#") if x.strip()]


def main():
    accounts = yyb_accounts()
    manual = manual_tokens()
    if not accounts and not manual:
        log("未配置账号：请设置 YYB_SERVER（YYB模式）或 YILI_ACCESS_TOKENS（手动模式）")
        sys.exit(1)

    summary = []

    # YYB 模式
    for idx, (endpoint, ref) in enumerate(accounts, 1):
        log("=" * 56)
        log("YYB 账号 %d/%d  %s@%s" % (idx, len(accounts), endpoint, mask(ref)))
        try:
            code = yyb_get_code(endpoint, ref)
            log("  取 code 成功（长度 %d，内容已脱敏）" % len(code))
            at = exchange_code_for_token(code)
            if not at:
                log("  ★ 未取到 access-token：请补抓 code 换登录态接口，填入 LOGIN_EXCHANGE")
                summary.append("YYB账号%s: 未取到access-token（需补抓登录接口）" % mask(ref))
                continue
            info = oauth(at)
            log("  登录成功 (openid=%s，昵称已脱敏)" % mask(info.get("openid", "")))
            client = RanchClient(info["openid"], info["token"])
            results, exchanged = client.run()
            ok = sum(1 for _, d in results if d.get("errcode") == 1)
            for name, d in results:
                if d.get("errcode") == 1:
                    log("  %-14s 成功 %s" % (name, json.dumps(d.get("data", {}), ensure_ascii=False)[:150]))
                else:
                    log("  %-14s 失败 errcode=%s %s" % (name, d.get("errcode"), d.get("msg", "")))
            summary.append("YYB账号%s: 成功%d/%d, 积分%s, 兑换%d次" % (mask(ref), ok, len(results), client.score, exchanged))
        except Exception as e:
            log("  异常: %s" % e)
            summary.append("YYB账号%s: 异常 %s" % (mask(ref), e))
        time.sleep(2)

    # 手动 token 模式
    for idx, at in enumerate(manual, 1):
        log("=" * 56)
        log("手动账号 %d/%d  token=%s（已脱敏）" % (idx, len(manual), mask(at)))
        try:
            info = oauth(at)
            client = RanchClient(info["openid"], info["token"])
            results, exchanged = client.run()
            ok = sum(1 for _, d in results if d.get("errcode") == 1)
            summary.append("手动账号%d: 成功%d/%d, 积分%s, 兑换%d次" % (idx, ok, len(results), client.score, exchanged))
        except Exception as e:
            log("  异常: %s" % e)
            summary.append("手动账号%d: 异常 %s" % (idx, e))
        time.sleep(2)

    log("=" * 56)
    log("===== 汇总 =====")
    for s in summary:
        log(s)

    try:
        from notify import send as notify_send
        notify_send("活力伊利牧场", "\n".join(summary))
    except Exception:
        pass


if __name__ == "__main__":
    main()
