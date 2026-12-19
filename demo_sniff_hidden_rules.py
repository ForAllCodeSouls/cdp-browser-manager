"""演示「隐藏但计数」过滤规则效果（不连真实浏览器，用真实 query_rows 逻辑）。

运行：python demo_sniff_hidden_rules.py
构造一批典型请求，套用几条隐藏规则，打印「隐藏前 / 隐藏后」对比，
证明：被隐藏的请求不显示，但仍计入总数与 by_type/by_status/by_instance/by_method 统计。
"""
import app.main  # noqa: F401  触发 core 绑定
from app import global_capture_core as g

# 一批示例流量：正常页面 + 图片/字体/统计脚本 + 404/500 + 第三方埋点
SAMPLE = [
    # (url, type, status, inst, method)
    ("https://shop.example.com/",              "document",   200, "浏览器A", "GET"),
    ("https://shop.example.com/app.js",        "script",     200, "浏览器A", "GET"),
    ("https://shop.example.com/style.css",     "stylesheet", 200, "浏览器A", "GET"),
    ("https://shop.example.com/logo.png",      "image",      200, "浏览器A", "GET"),
    ("https://shop.example.com/banner.jpg",    "image",      200, "浏览器A", "GET"),
    ("https://shop.example.com/icon.woff2",    "font",       200, "浏览器A", "GET"),
    ("https://shop.example.com/api/cart",      "fetch",      200, "浏览器A", "GET"),
    ("https://shop.example.com/api/checkout",  "fetch",      500, "浏览器A", "POST"),
    ("https://www.google-analytics.com/analytics.js", "script", 200, "浏览器A", "GET"),
    ("https://static.ads.com/banner.js",       "script",     200, "浏览器B", "GET"),
    ("https://cdn.example.com/missing.png",    "image",      404, "浏览器B", "GET"),
    ("https://api.example.com/v1/order",       "xhr",        201, "浏览器B", "POST"),
]


def load_sample():
    with g._RECORD_LOCK:
        g._RECORDS.clear()
        g._PENDING.clear()
    g._SEQ[0] = 0
    for i, (url, typ, status, inst, method) in enumerate(SAMPLE, 1):
        with g._RECORD_LOCK:
            g._SEQ[0] += 1
            g._RECORDS.append({
                "seq": g._SEQ[0], "ts": 1700000000000 + i, "sid": "s1",
                "inst": inst, "mode": "shared", "tid": "t1",
                "tab_title": "示例页面", "tab_url": "https://shop.example.com/",
                "rid": "r%d" % i, "method": method, "url": url, "status": status,
                "status_text": "", "type": typ, "mime": "", "size": 1024,
                "duration_ms": 20, "req_headers": {}, "resp_headers": {},
                "failed": "", "from_cache": False, "wall_time": "",
            })


def apply_rule(name, rule):
    g._save_filters(rule)
    r = g.query_rows({})
    shown = len(r["rows"])
    hidden = r["filtered"]
    total = r["total"]
    print(f"\n【{name}】")
    print(f"  规则: {rule}")
    print(f"  总请求 = {total}  显示 = {shown}  已隐藏 = {hidden}")
    print(f"  统计 by_type  = {r['stats']['by_type']}")
    print(f"  统计 by_status= {r['stats']['by_status']}")
    print(f"  显示的行:")
    for row in r["rows"]:
        print(f"    - [{row['status']}] {row['type']:<10} {row['url']}")
    # 断言：隐藏前后总数不变（隐藏只影响显示，不影响统计）
    assert total == len(SAMPLE), "总数应等于样本数"
    assert shown + hidden == total, "显示 + 隐藏 应等于总数"
    return {"rule": name, "total": total, "shown": shown, "hidden": hidden,
            "by_type": r["stats"]["by_type"], "by_status": r["stats"]["by_status"]}


def main():
    print("=" * 70)
    print("全局抓包「隐藏但计数」规则效果演示")
    print("=" * 70)
    load_sample()
    results = []

    # 基准：无规则
    g._save_filters(g.default_filters())
    base = g.query_rows({})
    print(f"\n【基准：无过滤规则】总请求 = {base['total']}，全部显示 = {len(base['rows'])}")

    results.append(apply_rule("规则1：隐藏 image + font 类型",
                              {"hide_types": ["image", "font"]}))
    results.append(apply_rule("规则2：隐藏 4xx + 5xx 状态码",
                              {"hide_status": ["4xx", "5xx"]}))
    results.append(apply_rule("规则3：隐藏埋点关键字 analytics/ads",
                              {"hide_keywords": ["google-analytics", "ads.com"]}))
    results.append(apply_rule("规则4：正则隐藏所有静态资源",
                              {"hide_regex": r".*\.(png|jpg|woff2|css)$"}))
    results.append(apply_rule("规则5：组合（image + 4xx/5xx + 埋点）",
                              {"hide_types": ["image"], "hide_status": ["4xx", "5xx"],
                               "hide_keywords": ["google-analytics"]}))

    # include_hidden：临时显示已隐藏
    g._save_filters({"hide_types": ["image", "font"]})
    inc = g.query_rows({"include_hidden": 1})
    print(f"\n【勾选「显示已隐藏」】显示 = {len(inc['rows'])}（含被隐藏项），已隐藏计数仍 = {inc['filtered']}")

    print("\n" + "=" * 70)
    print("汇总对比（总数始终 = %d，隐藏项仍计入 by_type/by_status）:" % len(SAMPLE))
    print(f"  {'规则':<32}{'总':>4}{'显示':>6}{'隐藏':>6}")
    for x in results:
        print(f"  {x['rule']:<32}{x['total']:>4}{x['shown']:>6}{x['hidden']:>6}")
    print("=" * 70)


if __name__ == "__main__":
    main()
