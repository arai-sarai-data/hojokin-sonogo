"""補助金をもらった会社は、その後どうなったか
- 事業再構築補助金の採択結果（公式サイトの全国統合版PDF、各回）から 法人番号・都道府県・事業者名・事業計画名・認定支援機関 を読む
- 国税庁 法人番号公表サイトの全件データ（CSV・Unicode・全国）と突き合わせ、採択日より後に閉鎖された法人を数える
法人番号の全件データ（約250MB）は自動でダウンロードする。うまくいかないときは、ブラウザで
「CSV形式・Unicode 全国」の zip をダウンロードし、このフォルダの raw/houjin_zenkoku.zip に置けば、それを使う。
"""
import csv
import datetime as dt
import io
import re
import unicodedata
import zipfile
from urllib.parse import urljoin
from collections import Counter, defaultdict

from lib import oc

RESULT = "https://jigyou-saikouchiku.go.jp/result.php"
ZENKEN = "https://www.houjin-bangou.nta.go.jp/download/zenken/"
DETAIL = "https://www.houjin-bangou.nta.go.jp/henkorireki-johoto.html?selHouzinNo=%s"
CAUSE = {"01": "清算の結了等", "11": "合併による解散等", "21": "登記官による閉鎖", "31": "その他の清算の結了等"}
GONE = ("01", "21", "31")          # 合併(11)は「消えた」に数えない
KIND = {"301": "株式会社", "302": "有限会社", "303": "合名会社", "304": "合資会社", "305": "合同会社"}
THEMES = [("サウナ", r"サウナ"), ("キャンプ・グランピング", r"キャンプ|グランピング"), ("焼肉", r"焼肉|焼き肉"),
          ("からあげ", r"から揚げ|唐揚げ|からあげ"), ("冷凍食品・自販機", r"冷凍|自販機|自動販売機"), ("テイクアウト・宅配", r"テイクアウト|宅配|デリバリー"),
          ("ＥＣ・ネット通販", r"EC|ＥＣ|ネット通販|オンラインショップ|通信販売"), ("オンライン化", r"オンライン"),
          ("民泊・宿泊", r"民泊|宿泊|ホテル|旅館|ゲストハウス"), ("ゴルフ", r"ゴルフ"), ("エステ・美容", r"エステ|美容|脱毛|ネイル"),
          ("フィットネス・ジム", r"フィットネス|ジム|パーソナルトレーニング"), ("ドローン", r"ドローン"), ("ＤＸ・ＩＴ", r"DX|ＤＸ|IT|ＩＴ|システム|アプリ"),
          ("農業・六次産業", r"農業|農産|六次|6次|野菜|果物"), ("介護・福祉", r"介護|福祉|障がい|障害"), ("飲食店", r"飲食|レストラン|カフェ|居酒屋|ラーメン"),
          ("製造", r"製造|加工|生産"), ("医療", r"医療|クリニック|歯科"), ("不動産", r"不動産|賃貸"), ("太陽光・脱炭素", r"太陽光|脱炭素|カーボン|再生可能")]


def nk(s):
    return unicodedata.normalize("NFKC", str(s or "")).replace("\n", "").strip()


# ---------------- 採択者一覧 ----------------
def rounds():
    """各回の 全国統合版PDF と 結果概要PDF（採択日を読むため）"""
    html = oc.decode(oc.get(RESULT))
    pdfs = oc.links(RESULT, r"/pdf/result/[^/]+\.pdf$", html)
    out = {}
    for u in pdfs:
        f = u.rsplit("/", 1)[-1]
        m = re.search(r"all_?(\d{1,2})\.pdf$", f)
        if m and "gaiyo" not in f:
            out.setdefault(int(m.group(1)), {})["list"] = u
        m = re.search(r"kekka_gaiyou_?(\d{1,2})\.pdf$", f)
        if m:
            out.setdefault(int(m.group(1)), {})["gaiyou"] = u
    out = {k: v for k, v in out.items() if "list" in v}
    oc.check(len(out) >= 5, "採択結果PDF（全国統合版）が少なすぎます: %s" % sorted(out))   # 公式サイトに残っているのは第8回以降
    return out


def adopt_date(u):
    """結果概要PDFの最初のページから採択（公表）日を読む。"""
    import pdfplumber
    try:
        b = oc.get(u, cache="saitaku/" + u.rsplit("/", 1)[-1])
        with pdfplumber.open(io.BytesIO(b)) as pdf:
            t = nk(pdf.pages[0].extract_text() or "")
    except Exception as e:  # noqa
        oc.log("概要PDFを読めません", u, e)
        return ""
    m = re.search(r"令和(\d+)年(\d+)月(?:(\d+)日)?", t)
    if m:   # 概要には「令和5年4月」のように月までしか書かれていないことが多い：その月の1日とする
        return "%04d-%02d-%02d" % (2018 + int(m.group(1)), int(m.group(2)), int(m.group(3) or 1))
    m = re.search(r"(20\d\d)年(\d+)月(?:(\d+)日)?", t)
    return "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3) or 1)) if m else ""


def parse_list(u, rnd):
    """採択者一覧PDF → [{no, pref, name, plan, shien}]。表の見出しで列を決め、続くページは同じ列順として読む。"""
    import pdfplumber
    b = oc.get(u, timeout=600, cache="saitaku/" + u.rsplit("/", 1)[-1])
    rows, cols = [], None
    with pdfplumber.open(io.BytesIO(b)) as pdf:
        for pi, page in enumerate(pdf.pages):
            for tb in page.extract_tables() or []:
                for r in tb:
                    cells = [nk(c) for c in r]
                    joined = "".join(cells)
                    if "法人番号" in joined:
                        cols = {}
                        for j, c in enumerate(cells):
                            if "法人番号" in c:
                                cols["no"] = j
                            elif "都道府県" in c:
                                cols["pref"] = j
                            elif ("事業者名" in c or "申請者名" in c or "事業者" == c) and "name" not in cols:
                                cols["name"] = j
                            elif "事業計画名" in c:
                                cols["plan"] = j
                            elif "支援機関" in c:
                                cols["shien"] = j
                            elif "業種" in c:
                                cols["gyoshu"] = j
                        continue
                    no = next((re.sub(r"\D", "", c) for c in cells if re.fullmatch(r"\d{13}", re.sub(r"\D", "", c))), None)
                    if not no:
                        continue
                    get = lambda k: cells[cols[k]] if cols and k in cols and cols[k] < len(cells) else ""
                    pref = get("pref") or next((c for c in cells if c in oc.PREF), "")
                    rows.append({"no": no, "pref": pref, "name": get("name"), "plan": get("plan"), "shien": get("shien"), "gyoshu": get("gyoshu"), "round": rnd})
            if pi % 200 == 0:
                oc.log("第%d回" % rnd, "page", pi, len(rows))
    if not rows:   # 表として読めないPDFは、文字列から法人番号だけ拾う
        with pdfplumber.open(io.BytesIO(b)) as pdf:
            for page in pdf.pages:
                for line in nk(page.extract_text() or "").splitlines():
                    m = re.search(r"(?<!\d)(\d{13})(?!\d)", line)
                    if m:
                        rows.append({"no": m.group(1), "pref": next((p for p in oc.PREF if p in line), ""), "name": "", "plan": "",
                                     "shien": "", "gyoshu": "", "round": rnd})
    return rows


def valid_no(n):
    """法人番号の検査用数字（先頭1桁）を確かめる。"""
    d = [int(x) for x in n]
    s = sum(d[i] * (1 if (13 - i) % 2 else 2) for i in range(1, 13))   # 下から n 桁目：奇数桁×1、偶数桁×2
    return d[0] == 9 - s % 9


# ---------------- 法人番号 全件 ----------------
def zenken_zip():
    local = oc.RAW / "houjin_zenkoku.zip"
    if local.exists() and local.stat().st_size > 100e6:
        oc.log("手元の全件データを使います", local)
        return local
    s = oc._session
    html = oc.decode(s.get(ZENKEN, timeout=120).content)
    form = re.search(r'(?is)<form\b[^>]*action="([^"]+)"[^>]*>(.*?)</form>', html)
    oc.check(form, "全件ダウンロードのフォームが見つかりません（raw/houjin_zenkoku.zip に手動で置いてください）")
    hidden = {}
    for tag in re.findall(r"(?is)<input\b[^>]*>", form.group(0)):
        at = dict(re.findall(r'([\w.-]+)\s*=\s*"([^"]*)"', tag))
        if at.get("type", "").lower() == "hidden" and at.get("name"):
            hidden[at["name"]] = at.get("value", "")
    oc.check(any("token" in k.lower() for k in hidden), "フォームの確認用の値が見つかりません: %s" % list(hidden))
    i = html.find('id="csv-unicode"')
    oc.check(i > 0, "CSV・Unicode版の欄が見つかりません（raw/houjin_zenkoku.zip に手動で置いてください）")
    m = re.search(r"doDownload\((\d+)\)", html[i:])      # 各欄の最初が「全国」
    oc.check(m and "全国" in re.sub(r"<[^>]+>", "", html[i:i + m.start()]), "全国ファイルの番号が見つかりません（raw/houjin_zenkoku.zip に手動で置いてください）")
    fileno = m.group(1)
    action = urljoin(ZENKEN, form.group(1))
    data = dict(hidden, event="download", selDlFileNo=fileno)
    oc.log("全件データをダウンロードします", action, fileno)
    with s.post(action, data=data, stream=True, timeout=1800, headers={"Referer": ZENKEN}) as r:
        r.raise_for_status()
        tmp = local.with_suffix(".part")
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    oc.check(tmp.stat().st_size > 100e6 and zipfile.is_zipfile(tmp), "全件データのダウンロードに失敗しました（%d bytes）" % tmp.stat().st_size)
    tmp.replace(local)
    return local


def scan_houjin(path, wanted, base_from):
    """全件CSVを1行ずつ読み、採択法人の情報と、比較用（全会社）の閉鎖率を集計する。"""
    info = {}
    base_n = base_gone = 0
    n = 0
    with zipfile.ZipFile(path) as z:
        names = [x for x in z.namelist() if x.lower().endswith(".csv")]
        oc.check(names, "全件データのzipにCSVがありません")
        for nm in names:
            with z.open(nm) as fb:
                for r in csv.reader(io.TextIOWrapper(fb, encoding="utf-8-sig", newline="")):
                    n += 1
                    if len(r) < 23:
                        continue
                    no, kind, close, cause, assign = r[1], r[8], r[18], r[19], r[22]
                    if kind in KIND and assign and assign < base_from and (not close or close >= base_from):
                        base_n += 1
                        if close and cause in GONE:
                            base_gone += 1
                    if no in wanted:
                        info[no] = {"name": r[6], "kind": KIND.get(kind, kind), "pref": r[9], "city": r[10],
                                    "close": close, "cause": cause, "succ": r[20]}
                    if n % 1000000 == 0:
                        oc.log("法人番号データ", n)
    oc.check(n > 4_000_000, "法人番号の全件データが少なすぎます(%d行)" % n)
    return info, base_n, base_gone, n


def run():
    rs = rounds()
    oc.log("回", sorted(rs))
    adopt = []
    dates = {}
    for k in sorted(rs):
        dates[k] = adopt_date(rs[k]["gaiyou"]) if rs[k].get("gaiyou") else ""
        rows = parse_list(rs[k]["list"], k)
        oc.log("第%d回" % k, "採択（法人番号あり）", len(rows), "採択日", dates[k])
        oc.check(len(rows) > 300, "第%d回の採択者一覧の読み取りが少なすぎます(%d)" % (k, len(rows)))
        adopt += rows
    bad = [r for r in adopt if not valid_no(r["no"])]
    oc.check(len(bad) < len(adopt) * 0.01, "法人番号の検査用数字が合わないものが多すぎます(%d)" % len(bad))
    adopt = [r for r in adopt if valid_no(r["no"])]
    oc.check(len(adopt) > 10000, "採択された法人が少なすぎます(%d)" % len(adopt))
    known = [d for d in dates.values() if d]
    first_date = min(known) if known else "2021-06-01"

    info, base_n, base_gone, nrows = scan_houjin(zenken_zip(), {r["no"] for r in adopt}, first_date)
    miss = sum(1 for r in adopt if r["no"] not in info)
    oc.check(miss < len(adopt) * 0.02, "法人番号データに見つからない採択法人が多すぎます(%d/%d)" % (miss, len(adopt)))

    # 同じ会社が複数回採択されることがある：会社ごとに最初の採択で数える
    first = {}
    for r in sorted(adopt, key=lambda r: r["round"]):
        first.setdefault(r["no"], r)
    today = dt.date.today().isoformat()
    comp = []
    for no, r in first.items():
        h = info.get(no)
        if not h:
            continue
        d = dates.get(r["round"]) or first_date
        gone = bool(h["close"]) and h["close"] >= d and h["cause"] in GONE
        merged = bool(h["close"]) and h["close"] >= d and h["cause"] == "11"
        days = (dt.date.fromisoformat(h["close"]) - dt.date.fromisoformat(d)).days if gone else None
        comp.append(dict(r, name=r["name"] or h["name"], hname=h["name"], kind=h["kind"], pref=r["pref"] or h["pref"],
                         date=d, gone=gone, merged=merged, close=h["close"], cause=CAUSE.get(h["cause"], ""), days=days))
    G = [c for c in comp if c["gone"]]
    rate = len(G) / len(comp)
    oc.check(0 < rate < 0.5, "消滅率が想定外です(%.3f)" % rate)
    base = base_gone / base_n if base_n else None

    def agg(key, minn):
        d = defaultdict(list)
        for c in comp:
            if c.get(key):
                d[c[key]].append(c)
        out = []
        for k, v in d.items():
            if len(v) < minn:
                continue
            g = sum(1 for c in v if c["gone"])
            out.append({"k": k, "n": len(v), "gone": g, "rate": g / len(v), "merged": sum(1 for c in v if c["merged"])})
        return sorted(out, key=lambda x: (-x["rate"], -x["n"]))

    cnum = lambda k, l, le, f=None, bar=False: {"key": k, "label": l, "label_en": le, "type": "num", "fmt": f, "bar": bar}
    cols = lambda l, le: [{"key": "k", "label": l, "label_en": le}, cnum("rate", "消滅率", "Closed share", "pct", True),
                          cnum("gone", "消えた会社", "Closed"), cnum("n", "採択された会社", "Adopted"), cnum("merged", "合併で消滅（参考）", "Merged")]
    period = "第%d回〜第%d回（%s採択分まで）" % (min(rs), max(rs), max(known) if known else "")
    meth = ("事業再構築補助金の公式の採択者一覧（%s）に載っている法人番号%d社分を、国税庁の法人番号公表サイトの全件データ（%s時点の最新）と突き合わせました。"
            "消滅率＝採択日より後に『清算の結了等』『登記官による閉鎖』『その他の清算の結了等』で閉鎖された会社の割合。"
            "『合併による解散等』は別に数えています。同じ会社が複数回採択された場合は最初の回で数えます。"
            "参考：同じ期間（%s以降）に、それ以前からある会社（株式会社・有限会社・合名・合資・合同会社）全体が閉鎖された割合は %.1f%%（休眠会社の整理を含む）。"
            % (period, len(comp), today, first_date, (base or 0) * 100))
    meth_en = ("%d companies adopted by the Business Restructuring Subsidy (rounds %d-%d) were matched by corporate number with the National Tax Agency's "
               "full corporate register. Closed share = closed after the adoption date by liquidation or registrar closure (mergers counted separately). "
               "For reference, %.1f%% of all companies existing before %s have closed since." % (len(comp), min(rs), max(rs), (base or 0) * 100, first_date))
    R = []
    rd = agg("round", 1)
    for x in rd:
        x["label"] = "第%d回" % x["k"]
        x["date"] = dates.get(x["k"], "")
    rd.sort(key=lambda x: x["k"])
    R.append({"id": "round", "tab": "回ごと", "tab_en": "By round", "title": "採択された回ごとの消滅率",
              "title_en": "Closed share by subsidy round", "desc": "早い回ほど、採択から時間がたっています。公式サイトに採択者一覧が残っている第8回以降が対象です。",
              "rows": rd, "method": meth, "method_en": meth_en, "share_label": "label", "share_value": "rate",
              "chart": {"type": "bar", "x": "label", "y": "rate", "n": 20},
              "columns": [{"key": "label", "label": "回", "label_en": "Round"}, {"key": "date", "label": "採択日", "label_en": "Adopted"}] + cols("", "")[1:]})
    pr = agg("pref", 300)
    R.append({"id": "pref", "tab": "都道府県別", "tab_en": "By prefecture", "title": "都道府県別 補助金採択企業の消滅率",
              "title_en": "Closed share by prefecture", "rows": pr, "method": meth, "method_en": meth_en,
              "share_label": "k", "share_value": "rate", "columns": cols("都道府県", "Prefecture")})
    th = []
    for lab, pat in THEMES:
        v = [c for c in comp if re.search(pat, nk(c["plan"]))]
        if len(v) >= 100:
            g = sum(1 for c in v if c["gone"])
            th.append({"k": lab, "n": len(v), "gone": g, "rate": g / len(v), "merged": sum(1 for c in v if c["merged"])})
    th.sort(key=lambda x: -x["rate"])
    if th:
        R.append({"id": "theme", "tab": "事業のテーマ別", "tab_en": "By plan theme", "title": "新しい事業のテーマ別 消滅率",
                  "title_en": "Closed share by the theme of the new business", "desc": "事業計画名に含まれる言葉で分けました（1社が複数のテーマに入ることがあります）。",
                  "rows": th, "method": meth, "method_en": meth_en, "share_label": "k", "share_value": "rate", "columns": cols("テーマ", "Theme")})
    ORG = re.compile(r"法人|株式会社|有限会社|合同会社|銀行|信用金庫|信用組合|商工会|会議所|協同組合|公庫|財団|センター|機構|事務所|組合|協会|会社")
    for c in comp:
        c["shien_org"] = c["shien"] if ORG.search(c["shien"] or "") else ""
    for c in comp:
        c["gyoshu"] = re.sub(r"[，,]", "、", c.get("gyoshu") or "")
    gy = agg("gyoshu", 200)
    sh = []   # 消えた会社が少ないため、支援機関ごとの率は1〜2社の差で大きく変わる：公平でないので載せない
    if len(sh) >= 10:
        R.append({"id": "shien", "tab": "支援機関別", "tab_en": "By adviser", "title": "認定支援機関別 支援した会社の消滅率",
                  "title_en": "Closed share by certified adviser", "desc": "申請を支援した認定経営革新等支援機関ごと（50社以上を支援した法人・団体。個人は載せていません）。金融機関・税理士法人・コンサルティング会社などです。",
                  "rows": sh, "method": meth, "method_en": meth_en, "share_label": "k", "share_value": "rate",
                  "columns": cols("認定支援機関", "Adviser")})
    if gy:
        R.append({"id": "gyoshu", "tab": "業種別", "tab_en": "By industry", "title": "業種別 補助金採択企業の消滅率",
                  "title_en": "Closed share by industry", "rows": gy, "method": meth, "method_en": meth_en,
                  "share_label": "k", "share_value": "rate", "columns": cols("業種", "Industry")})
    fast = sorted([c for c in G if c["days"] is not None], key=lambda c: c["days"])
    R.append({"id": "fast", "tab": "すぐ消えた会社", "tab_en": "Closed fastest", "title": "採択から短い期間で消えた会社",
              "title_en": "Companies that closed soonest after adoption", "chart": False,
              "rows": [{"name": c["hname"], "name_url": DETAIL % c["no"], "days": c["days"], "pref": c["pref"], "round": "第%d回" % c["round"],
                        "plan": c["plan"], "close": c["close"], "cause": c["cause"]} for c in fast[:1000]],
              "method": meth, "method_en": meth_en, "share_label": "name", "share_value": "days",
              "columns": [{"key": "name", "label": "会社名（法人番号公表サイトへ）", "label_en": "Company", "type": "link"},
                          cnum("days", "採択から閉鎖まで（日）", "Days to closure", None, True), {"key": "pref", "label": "都道府県", "label_en": "Prefecture"},
                          {"key": "round", "label": "回", "label_en": "Round"}, {"key": "plan", "label": "事業計画名", "label_en": "Plan"},
                          {"key": "close", "label": "閉鎖日", "label_en": "Closed on"}, {"key": "cause", "label": "閉鎖の理由", "label_en": "Reason"}]})
    yr = Counter(c["close"][:4] for c in G)
    meta = {"data_period": period,
            "headline": "事業再構築補助金に採択された%s社のうち、%s社（%.1f%%）が採択後に登記上消えています。" % (
                format(len(comp), ","), format(len(G), ","), rate * 100),
            "headline_en": "Of %s companies adopted, %s (%.1f%%) have since closed." % (format(len(comp), ","), format(len(G), ","), rate * 100),
            "stats": [{"label": "照合した採択企業", "label_en": "Adopted companies matched", "value": len(comp), "unit": "社"},
                      {"label": "採択後に消えた会社", "label_en": "Closed after adoption", "value": len(G), "unit": "社"},
                      {"label": "消滅率", "label_en": "Closed share", "value": rate, "fmt": "pct"},
                      {"label": "参考：会社全体の閉鎖率（同期間）", "label_en": "All companies, same period", "value": base, "fmt": "pct"}],
            "closed_by_year": dict(sorted(yr.items())),
            "sources": [{"name": "事業再構築補助金 採択結果（第8回以降。第7回までは公式サイトから削除済み）", "org": "中小企業庁・事業再構築補助金事務局", "url": RESULT, "license": "公表資料（出典明記）"},
                        {"name": "法人番号公表サイト 基本3情報ダウンロード（全件）", "org": "国税庁", "url": ZENKEN, "license": "政府標準利用規約（第2.0版）・出典明記"}]}
    search = [{"n": c["hname"], "s": "%s 第%d回 %s" % (c["pref"], c["round"], c["shien"]),
               "k": [["事業計画", c["plan"][:40]], ["状態", "%s %s" % (c["close"], c["cause"])]], "u": DETAIL % c["no"]}
              for c in comp if c["gone"] or c["merged"]]
    search += [{"n": x["k"], "s": "認定支援機関", "k": [["消滅率", "%.1f%%" % (x["rate"] * 100)], ["支援した会社", "%d社" % x["n"]]]} for x in sh]
    oc.write(meta, R, search=search)


if __name__ == "__main__":
    oc.main(run)
