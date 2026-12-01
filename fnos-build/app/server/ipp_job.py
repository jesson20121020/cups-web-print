"""ipp_job.py — 直接问 CUPS 「这个任务现在打了几页」。

背景（2026-12-01）：
    打印进度原来是**按秒数估**的（`min(90, int(elapsed))`），跟页数没有关系；
    19 页的小册子打了 536 秒，进度条就一直是「90%」，而且前端根本看不到
    「已打印多少页 / 还剩多少页」。而 CUPS 其实一直在记真实页数：
    `job-media-sheets-completed` / `job-impressions-completed`
    （本机 TS3380-IPPS 队列实测 job 109 完成时这两个值都是 19）。

    这个模块用最小实现的 IPP `Get-Job-Attributes`（HTTP POST + application/ipp，
    只依赖标准库）去读：
      - job-state            真实状态（3 pending / 5 processing / 9 completed …）
      - job-media-sheets-completed / job-impressions-completed  已出纸页数
      - job-state-reasons    卡纸/缺纸等真实原因
      - time-at-processing / time-at-completed                   实际起止时间
    比「不在队列里就当打完了」可靠得多，也不用再靠队列位置猜。

用法：
    from ipp_job import get_job_attributes, job_state_name
    info = get_job_attributes('TS3380-IPPS', 109)
    info['job-state'] -> 9
    info['job-media-sheets-completed'] -> 19
"""
import logging
import struct
import urllib.request

LOG = logging.getLogger("cups.ipp")

# ---------------- IPP 常量 ----------------
IPP_VERSION = b"\x01\x01"          # IPP/1.1
OP_GET_JOB_ATTRIBUTES = 0x0009

TAG_INTEGER = 0x21
TAG_BOOLEAN = 0x22
TAG_ENUM = 0x23
TAG_NAME = 0x42
TAG_KEYWORD = 0x44
TAG_URI = 0x45
TAG_CHARSET = 0x47
TAG_LANGUAGE = 0x48
TAG_TEXT = 0x41

# 分隔符标签（只有 1 个字节，没有长度字段）
_GROUP_TAGS = {0x00, 0x01, 0x02, 0x04, 0x05}
_END_TAG = 0x03

# job-state（IPP 标准值）
JOB_STATE = {
    3: "pending",
    4: "held",
    5: "processing",
    6: "stopped",
    7: "canceled",
    8: "aborted",
    9: "completed",
}

# 我们关心的属性（其余不解析，省得日志里一堆噪音）
_WANTED = (
    "job-id",
    "job-state",
    "job-state-reasons",
    "job-media-sheets-completed",
    "job-impressions-completed",
    "job-printer-state-message",
    "job-printer-state-reasons",
    "time-at-creation",
    "time-at-processing",
    "time-at-completed",
    "job-name",
)


def _attr(tag, name, value):
    n = name.encode()
    v = value.encode() if isinstance(value, str) else value
    return struct.pack("!BH", tag, len(n)) + n + struct.pack("!H", len(v)) + v


def _int_attr(name, value):
    n = name.encode()
    return (struct.pack("!BH", TAG_INTEGER, len(n)) + n
            + struct.pack("!H", 4) + struct.pack("!i", int(value)))


def _build_request(printer_uri, job_id, request_id=1):
    body = IPP_VERSION
    body += struct.pack("!H", OP_GET_JOB_ATTRIBUTES)
    body += struct.pack("!I", request_id)
    body += b"\x01"                                    # operation-attributes-tag
    body += _attr(TAG_CHARSET, "attributes-charset", "utf-8")
    body += _attr(TAG_LANGUAGE, "attributes-natural-language", "en")
    body += _attr(TAG_URI, "printer-uri", printer_uri)
    body += _int_attr("job-id", job_id)
    body += b"\x03"                                    # end-of-attributes-tag
    return body


def _parse(data):
    """解析 IPP 响应，返回 {name: value or [values]}（多值属性给列表）。"""
    if len(data) < 8:
        return None, {}
    status = struct.unpack_from("!H", data, 2)[0]
    attrs = {}
    pos = 8
    last_name = None
    last_tag = None
    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag == _END_TAG:
            break
        if tag in _GROUP_TAGS:      # 分组分隔符：只有 1 字节
            last_name = None
            continue
        if pos + 2 > len(data):
            break
        nlen = struct.unpack_from("!H", data, pos)[0]
        pos += 2
        name = data[pos:pos + nlen].decode("utf-8", "replace")
        pos += nlen
        if pos + 2 > len(data):
            break
        vlen = struct.unpack_from("!H", data, pos)[0]
        pos += 2
        raw = data[pos:pos + vlen]
        pos += vlen

        # IPP 多值：后续属性名长度为 0 表示沿用上一个名字
        if name == "" and last_name:
            name, tag = last_name, last_tag
        last_name, last_tag = name, tag

        if tag == TAG_INTEGER and vlen == 4:
            value = struct.unpack("!i", raw)[0]
        elif tag == TAG_ENUM and vlen == 4:
            value = struct.unpack("!i", raw)[0]
        elif tag == TAG_BOOLEAN and vlen == 1:
            value = bool(raw[0])
        else:
            value = raw.decode("utf-8", "replace")

        if name in attrs:
            if not isinstance(attrs[name], list):
                attrs[name] = [attrs[name]]
            attrs[name].append(value)
        else:
            attrs[name] = value
    return status, attrs


def get_job_attributes(printer_name, job_id, host="localhost", port=631, timeout=5):
    """查一个 CUPS 任务的属性。

    Returns:
        dict: 至少包含 'job-state'(int) 与 'job-state-name'(str)；
              查不到/连不上时返回 {}（调用方自己决定怎么兜底）。
    """
    try:
        job_id = int(job_id)
    except (TypeError, ValueError):
        return {}

    queue_uri = f"ipp://{host}:{port}/printers/{printer_name}"
    body = _build_request(queue_uri, job_id)
    req = urllib.request.Request(
        f"http://{host}:{port}/printers/{printer_name}",
        data=body, method="POST",
        headers={"Content-Type": "application/ipp"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
    except Exception as exc:                     # CUPS 没起来 / 端口不通 / 超时
        LOG.debug("IPP 查询 job=%s 失败：%s", job_id, exc)
        return {}

    status, attrs = _parse(payload)
    if status is None:
        return {}
    if status != 0x0000:                         # successful-ok 以外的都是查询失败
        LOG.debug("IPP 查询 job=%s 返回 0x%04x", job_id, status)
        return {}

    out = {k: attrs[k] for k in _WANTED if k in attrs}
    state = out.get("job-state")
    if isinstance(state, int):
        out["job-state-name"] = JOB_STATE.get(state, f"unknown({state})")
    return out


def job_state_name(state):
    """把 IPP job-state 数字/字符串统一成 'processing' 这类名字。"""
    if isinstance(state, int):
        return JOB_STATE.get(state, f"unknown({state})")
    return str(state or "")


def sheets_done(info):
    """已出纸页数：优先 job-media-sheets-completed，其次 job-impressions-completed。

    - job-media-sheets-completed：实际走了几张纸（单面=页数；双面=页数/2）
    - job-impressions-completed：已经印的“面”数（双面时等于页数）
    进度按「面/页」算更贴近用户预期，所以两个都拿，取能用的。
    """
    if not info:
        return 0, 0
    sheets = info.get("job-media-sheets-completed")
    impressions = info.get("job-impressions-completed")
    try:
        sheets = int(sheets or 0)
    except (TypeError, ValueError):
        sheets = 0
    try:
        impressions = int(impressions or 0)
    except (TypeError, ValueError):
        impressions = 0
    return sheets, impressions


if __name__ == "__main__":                       # 手工排查：python3 ipp_job.py 队列名 job号
    import json
    import sys
    name = sys.argv[1] if len(sys.argv) > 1 else "TS3380-IPPS"
    jid = sys.argv[2] if len(sys.argv) > 2 else 1
    print(json.dumps(get_job_attributes(name, jid), ensure_ascii=False, indent=2))
