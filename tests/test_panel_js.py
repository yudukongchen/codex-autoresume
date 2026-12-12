"""Guard: the panel's embedded <script> must be valid JavaScript.

A Python-side syntax check passes even when the JS inside PANEL_HTML is
broken (the page then sits at "加载中" forever with no visible error), so
parse the script with node whenever it is installed.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest


class PanelJsSyntaxTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_recent_limit_is_local_and_preserves_full_list(self):
        from codex_autoresume.control import PANEL_HTML
        js = PANEL_HTML[PANEL_HTML.index("var recentLimit="):PANEL_HTML.index("function refresh(){")]
        script = """
const threads = Array.from({length:25}, (_,i)=>i);
const menu={}, trigger={focus(){}};
const document={getElementById:()=>trigger,querySelector:()=>menu};
function ddClose(){}
let saved, refreshes=0;
const localStorage = {getItem:()=>saved, setItem:(k,v)=>{saved=v}};
function refresh(){refreshes++}
function load(){
""" + js + """
return {recentThreads,setRecentLimit}}
const panel = load(), initial = panel.recentThreads(threads);
if((menu.innerHTML.match(/role="option"/g)||[]).length!==4)throw Error("options");
panel.setRecentLimit(10);
if(trigger.textContent!==10 || !menu.innerHTML.includes('aria-selected="true" onclick="setRecentLimit(10)"'))throw Error("selection");
console.log(JSON.stringify([initial,load().recentThreads(threads).length,
                            refreshes,threads.length]));
"""
        result = json.loads(subprocess.check_output(["node", "-e", script]))
        self.assertEqual(result, [list(range(5)), 10, 1, 25])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_quota_rings_show_remaining_and_keep_warning_colors(self):
        from codex_autoresume.control import PANEL_HTML
        js = PANEL_HTML.split("function lerp(", 1)[1].split("function etaTime(", 1)[0]
        script = "function lerp(" + js + """
function L(key){return {quotaLeft:"left", reset:"Resets"}[key]}
console.log(JSON.stringify([68,12,0,98,100,null].map(x=>ring(x,"5h","12:10"))))
"""
        rows = json.loads(subprocess.check_output(["node", "-e", script]))
        for row, remaining in zip(rows, [32, 88, 100, 2, 0]):
            self.assertIn('--p:%d"' % remaining, row)
            self.assertIn(str(remaining) + '%<small>left</small>', row)
            self.assertIn("Resets 12:10", row)
        self.assertIn("rgb(16,163,127)", rows[2])
        self.assertIn("rgb(229,83,75)", rows[4])
        self.assertIn(">--</div>", rows[5])
        self.assertNotIn("%<small>", rows[5])

    def test_script_parses(self):
        from codex_autoresume.control import PANEL_HTML
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        m = re.search(r"<script>(.*)</script>", PANEL_HTML, re.S)
        self.assertTrue(m and m.group(1).strip(), "no <script> in panel")
        fd, path = tempfile.mkstemp(suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(m.group(1))
            r = subprocess.run([node, "--check", path],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(
                r.returncode, 0,
                "panel JS syntax error:\n%s" % (r.stderr or "")[:2000])
        finally:
            os.unlink(path)


class PanelToastContrastTest(unittest.TestCase):
    """The 13px toast must stay readable in both themes (WCAG AA)."""

    @staticmethod
    def _block(css, selector):
        m = re.search(re.escape(selector) + r"\{([^}]*)\}", css, re.S)
        return dict(re.findall(r"(--[\w-]+):(#[0-9a-fA-F]{6})", m.group(1)))

    @staticmethod
    def _lum(color):
        rgb = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        rgb = [c / 12.92 if c <= 0.04045
               else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]

    def test_toast_text_contrast(self):
        from codex_autoresume.control import PANEL_HTML
        css = re.search(r"<style>(.*?)</style>", PANEL_HTML, re.S).group(1)
        toast = re.search(r"#toast\{([^}]*)\}", css, re.S).group(1)
        self.assertIn("color:var(--toast-fg)", toast)
        self.assertIn("background:var(--toast-bg)", toast)
        for name, selector in (("dark", ":root"), ("light", "html.light,body.light")):
            palette = self._block(css, selector)
            fg, bg = palette["--toast-fg"], palette["--toast-bg"]
            l1, l2 = self._lum(fg), self._lum(bg)
            ratio = (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)
            self.assertGreaterEqual(
                ratio, 4.5,
                "%s toast contrast %.2f < 4.5 (%s on %s)"
                % (name, ratio, fg, bg))


class PanelNewsHighlightTest(unittest.TestCase):
    """The news lexicon must give "reset" per-letter color spans."""

    @staticmethod
    def _rainbow(word: str) -> str:
        return ('<span class="hl-reset">'
                + "".join('<span class="rl">%s</span>' % ch for ch in word)
                + "</span>")

    def test_reset_keyword_gets_per_letter_spans(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        from codex_autoresume.control import PANEL_HTML
        js = re.search(r"<script>(.*)</script>", PANEL_HTML, re.S).group(1)
        m = re.search(r"function hlNews\(t\)\{.*?\}\)\}", js, re.S)
        self.assertTrue(m, "hlNews not found in panel script")
        harness = m.group(0) + r"""
const out = [
  hlNews("Day 20/ Rest and reset"),
  hlNews("Landed as announced reset at 15:00"),
  hlNews("Preset values keep their tone"),
  hlNews("Two resets happened")
];
console.log(JSON.stringify(out));
"""
        fd, path = tempfile.mkstemp(suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(harness)
            r = subprocess.run([node, path], capture_output=True, text=True,
                               timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr[:2000])
            plain, landed, preset, plural = json.loads(
                r.stdout.strip().splitlines()[-1])
        finally:
            os.unlink(path)
        self.assertIn(self._rainbow("reset"), plain)
        self.assertIn('class="hl-ok"', landed)
        self.assertIn(self._rainbow("reset"), landed)
        self.assertNotIn("hl-reset", preset)
        self.assertIn(self._rainbow("resets"), plural)

    def test_reset_highlight_has_no_pill_background(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertNotIn("--resetbg", PANEL_HTML)
        self.assertRegex(PANEL_HTML, r"\.hl-reset\{font-weight:700\}")


class PanelThemeTest(unittest.TestCase):
    """One theme button cycles auto/light/dark; auto follows the live media query."""

    def test_single_button_has_three_modes(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('id="themeBtn"', PANEL_HTML)
        self.assertIn('data-mode="auto"', PANEL_HTML)
        self.assertIn('onclick="cycleTheme()"', PANEL_HTML)
        self.assertNotIn("themebar", PANEL_HTML)
        self.assertNotIn('data-theme="auto"', PANEL_HTML)
        self.assertIn('var THEME="auto"', PANEL_HTML)
        self.assertNotIn("toggleTheme", PANEL_HTML)
        self.assertIn('addEventListener("change",_themeFollow)', PANEL_HTML)

    def test_cycle_order_auto_light_dark(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        from codex_autoresume.control import PANEL_HTML
        js = re.search(r"<script>(.*)</script>", PANEL_HTML, re.S).group(1)
        m = re.search(r"function cycleTheme\(\)\{[^\n]*\}", js)
        self.assertTrue(m, "cycleTheme not found in panel script")
        harness = m.group(0) + r"""
const out = [THEME];
for (let i = 0; i < 4; i++) { cycleTheme(); out.push(THEME); }
console.log(JSON.stringify(out));
"""
        fd, path = tempfile.mkstemp(suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write('var THEME="auto";\nfunction setTheme(m){THEME=m}\n' + harness)
            r = subprocess.run([node, path], capture_output=True, text=True,
                               timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr[:2000])
            got = json.loads(r.stdout.strip().splitlines()[-1])
        finally:
            os.unlink(path)
        self.assertEqual(got, ["auto", "light", "dark", "auto", "light"])

    def test_auto_resolver_tracks_media_query(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        from codex_autoresume.control import PANEL_HTML
        js = re.search(r"<script>(.*)</script>", PANEL_HTML, re.S).group(1)
        m = re.search(r"function themeIsLight\(\)\{[^\n]*\}", js)
        self.assertTrue(m, "themeIsLight not found in panel script")
        harness = m.group(0) + r"""
const cases = [
  ["auto", true], ["auto", false],
  ["dark", true], ["dark", false],
  ["light", true], ["light", false]
];
const out = cases.map(([mode, mq]) => {
  THEME = mode; MQL = {matches: mq};
  return themeIsLight();
});
console.log(JSON.stringify(out));
"""
        fd, path = tempfile.mkstemp(suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("var THEME, MQL;\n" + harness)
            r = subprocess.run([node, path], capture_output=True, text=True,
                               timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr[:2000])
            got = json.loads(r.stdout.strip().splitlines()[-1])
        finally:
            os.unlink(path)
        self.assertEqual(got, [True, False, False, False, True, True])


def _panel_js():
    from codex_autoresume.control import PANEL_HTML
    return re.search(r"<script>(.*)</script>", PANEL_HTML, re.S).group(1)


def _fn(js, name):
    """Extract one top-level function by brace matching."""
    i = js.index("function " + name + "(")
    j = js.index("{", i)
    depth = 0
    for k in range(j, len(js)):
        if js[k] == "{":
            depth += 1
        elif js[k] == "}":
            depth -= 1
            if depth == 0:
                return js[i:k + 1]
    raise AssertionError("unterminated function " + name)


def _run_node(harness):
    fd, path = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(harness)
        r = subprocess.run(["node", path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        assert r.returncode == 0, r.stderr[:2000]
        return json.loads(r.stdout.strip().splitlines()[-1])
    finally:
        os.unlink(path)


class PanelWeeklyEtaTest(unittest.TestCase):
    """Capped points at the weekly reset; exhausted at the real dry time."""

    def test_rows(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = "\n".join([_fn(js, "etaTime"), _fn(js, "etaRow")]) + r"""
var I18N={en:{weeklyfirst:"Weekly resets first",exhausted:"Exhausted"}};
function L(k){return I18N.en[k]||k}
function fmtMDHM(e){return "T"+Math.round(e)}
function fmtISO(iso){return "I("+iso+")"}
var common={rate_secondary:6.2,eta_secondary_capped:false,
            secondary_used:34,secondary_reset:9999};
var capped=etaRow("w",Object.assign({},common,{eta_secondary:1234,
               eta_secondary_capped:true}),
               "eta_secondary","rate_secondary",
               "secondary_exhausted_at","eta_secondary_capped");
var plain=etaRow("w",Object.assign({},common,{eta_secondary:1234}),
               "eta_secondary","rate_secondary",
               "secondary_exhausted_at","eta_secondary_capped");
var dry=etaRow("w",Object.assign({},common,{eta_secondary:null,
               rate_secondary:null,secondary_used:100,
               secondary_exhausted_at:"2026-10-26T05:21:22Z"}),
               "eta_secondary","rate_secondary",
               "secondary_exhausted_at","eta_secondary_capped");
var dry0=etaRow("w",Object.assign({},common,{eta_secondary:null,
               rate_secondary:null,secondary_used:100,
               secondary_exhausted_at:null}),
               "eta_secondary","rate_secondary",
               "secondary_exhausted_at","eta_secondary_capped");
console.log(JSON.stringify([capped,plain,dry,dry0]));
"""
        capped, plain, dry, dry0 = _run_node(harness)
        self.assertIn("Weekly resets first", capped)
        self.assertNotIn("%/h", capped)
        self.assertIn("T1234", plain)
        self.assertIn("6.2%/h", plain)
        # the real exhaustion instant, never the weekly reset (T9999)
        self.assertIn("Exhausted \u00b7 I(2026-10-26T05:21:22Z)", dry)
        self.assertNotIn("T9999", dry)
        self.assertIn("Exhausted", dry0)
        self.assertNotIn("\u00b7", dry0)
        self.assertNotIn("T9999", dry0)


class PanelLandedTest(unittest.TestCase):
    """Landed is a full reset: no weekly label, and it grays with age."""

    def test_landed_has_no_weekly_label(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = "\n".join([_fn(js, "hexRGB"), _fn(js, "cssRGB"),
                             _fn(js, "mixRGB"), _fn(js, "freshStyle"),
                             _fn(js, "annRowsFor")]) + r"""
var document={documentElement:{}};
function getComputedStyle(){return{getPropertyValue:function(n){
 return {"--warn":"#e0a341","--accent":"#10a37f",
         "--dim":"#87929a"}[n]||""}}}
var I18N={en:{forecast:"Forecast",landed:"Landed",card:"Credits",wk:"Weekly"}};
function L(k){return I18N.en[k]||k}
function kvRow(k,v){return k+"="+v+"\n"}
function esc(s){return String(s)}
function fmtISO(iso){return "I("+iso+")"}
function fmtMDHM(e){return "T"+Math.round(e)}
var weeklyOnly={announcement:null,credit_events:[],
  reset_events:[{kind:"weekly",at:"2026-10-26T05:21:22Z"},
                {kind:"credit",at:"2026-10-20T01:00:00Z"}]};
var creditNew={announcement:null,reset_events:[],
  credit_events:[{landed_at:"2026-10-27T00:00:00Z",title:"Reset"}]};
console.log(JSON.stringify([annRowsFor(weeklyOnly),annRowsFor(creditNew)]));
"""
        weekly, credit = _run_node(harness)
        self.assertIn("Landed=", weekly)
        self.assertIn("I(2026-10-26T05:21:22Z)", weekly)
        self.assertNotIn("Weekly", weekly)
        self.assertNotIn("\u00b7", weekly)
        self.assertIn("Credits", credit)
        self.assertIn("I(2026-10-27T00:00:00Z)", credit)


class PanelFreshnessTest(unittest.TestCase):
    """Freshness is a color shift toward gray within a 24h horizon."""

    def test_style_decays_with_distance(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = "\n".join([_fn(js, "hexRGB"), _fn(js, "cssRGB"),
                             _fn(js, "mixRGB"),
                             _fn(js, "freshStyle")]) + r"""
var STYLES={"--warn":"#e0a341","--accent":"#10a37f","--dim":"#87929a"};
var document={documentElement:{}};
function getComputedStyle(){return{getPropertyValue:function(n){return STYLES[n]||""}}}
var now=Date.now()/1000;
function rgb(s){var m=/color:rgb\((\d+),(\d+),(\d+)\)/.exec(s);
 return m?[+m[1],+m[2],+m[3]]:null}
console.log(JSON.stringify({
  nearF:rgb(freshStyle(now,"forecast")),
  halfF:rgb(freshStyle(now+12*3600,"forecast")),
  farF:rgb(freshStyle(now+24*3600,"forecast")),
  staleF:rgb(freshStyle(now-48*3600,"forecast")),
  nearL:rgb(freshStyle(now-60,"landed")),
  halfL:rgb(freshStyle(now-12*3600,"landed")),
  oldL:rgb(freshStyle(now-24*3600,"landed")),
  none:freshStyle(null,"landed"),
  rawF:freshStyle(now,"forecast")
}));
"""
        got = _run_node(harness)
        warn, accent, gray = [224, 163, 65], [16, 163, 127], [135, 146, 154]
        self.assertEqual(got["nearF"], warn)
        self.assertEqual(got["farF"], gray)
        self.assertEqual(got["staleF"], gray)
        self.assertEqual(got["nearL"], accent)
        self.assertEqual(got["oldL"], gray)
        for mid, hi, lo in ((got["halfF"], warn, gray),
                            (got["halfL"], accent, gray)):
            self.assertNotEqual(mid, hi)
            self.assertNotEqual(mid, lo)
            for c, a, b in zip(mid, hi, lo):
                self.assertGreaterEqual(c, min(a, b))
                self.assertLessEqual(c, max(a, b))
        self.assertEqual(got["none"], "")
        # color only: no opacity fade, no filter
        self.assertIn("color:rgb(", got["rawF"])
        self.assertNotIn("opacity", got["rawF"])
        self.assertNotIn("filter", got["rawF"])


class PanelVersionTest(unittest.TestCase):
    """The running daemon's version sits next to the title in muted gray."""

    def test_version_next_to_title(self):
        import codex_autoresume
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('<span class="ver">v%s</span>'
                      % codex_autoresume.__version__, PANEL_HTML)
        self.assertNotIn("__CXR_VERSION__", PANEL_HTML)
        self.assertRegex(PANEL_HTML,
                         r"\.ver\{[^}]*font-size:11px[^}]*color:var\(--dim\)")

    def test_version_survives_language_switch(self):
        from codex_autoresume.control import PANEL_HTML
        # applyLang() rewrites textContent of [data-i18n]; the version span
        # must stay OUTSIDE the h1 or switching language would erase it
        self.assertIn('<h1 data-i18n="title">Codex Guard</h1>'
                      '<span class="ver">', PANEL_HTML)


if __name__ == "__main__":
    unittest.main()


class PanelHeaderTest(unittest.TestCase):
    """Header chrome: theme + language icons only, English default, no chips."""

    def test_header_has_theme_and_language_icons_only(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertRegex(
            PANEL_HTML,
            r'<button class="btn-mini icon" id="langBtn"[^>]*>\s*<svg')
        self.assertIn('id="themeBtn"', PANEL_HTML)
        self.assertNotIn('id="refreshBtn"', PANEL_HTML)
        self.assertNotIn('L("refresh")', PANEL_HTML)
        self.assertNotIn('refreshed', PANEL_HTML)
        self.assertIn(
            'setInterval(function(){if(!document.hidden)refresh()},5000)',
            PANEL_HTML)

    def test_english_is_default_language(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('<html lang="en">', PANEL_HTML)
        self.assertIn('<title>Codex Guard Console</title>', PANEL_HTML)
        self.assertIn('<h1 data-i18n="title">Codex Guard</h1>', PANEL_HTML)
        self.assertIn('var LNG="en"', PANEL_HTML)
        self.assertIn('localStorage.getItem("cglang")||"en"', PANEL_HTML)

    def test_status_chips_reduced_to_dry_run(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertNotIn('L("running")', PANEL_HTML)
        self.assertNotIn('L("pausedC")', PANEL_HTML)
        self.assertNotIn('"LIVE"', PANEL_HTML)
        self.assertIn('s.dry_run?\'<span class="chip dry">DRY-RUN</span>\':""',
                      PANEL_HTML)


class PanelEscapingTest(unittest.TestCase):
    """Dynamic text reaches innerHTML only through esc()/jsq()."""

    def test_news_text_and_thread_ids_go_through_escapers(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn("hlNews(esc(stripTco(e.text)))", PANEL_HTML)
        self.assertNotIn("hlNews(esc(e.text))", PANEL_HTML)
        self.assertNotIn("hlNews(e.text)", PANEL_HTML)
        self.assertIn('title="\'+L("postAt")+\'">\'+\n esc(fmtPostAt(e.at))',
                      PANEL_HTML)
        self.assertIn("setT(\\''+jsq(t.id)", PANEL_HTML)
        self.assertNotIn("setT(\\''+t.id", PANEL_HTML)

    def test_esc_and_jsq_neutralise_markup(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        from codex_autoresume.control import PANEL_HTML
        js = re.search(r"<script>(.*)</script>", PANEL_HTML, re.S).group(1)
        m = re.search(r"(function esc\(s\)\{.*?)(?=/\* reading position)", js,
                      re.S)
        self.assertTrue(m, "esc/hlNews not found in panel script")
        harness = m.group(1) + r"""
const out = {
  esc: esc("<img src=x onerror='alert(1)'>&\""),
  news: hlNews(esc("<img src=x onerror=alert(1)> reset at 15:00")),
  tco: stripTco("Terra is back now https://t.co/1ilnCkAPuy"),
  tcoLead: stripTco("https://t.co/Fgy0dBAHsJ has landed"),
  jsq: jsq("a'b\\c<d\"e&f")
};
console.log(JSON.stringify(out));
"""
        fd, path = tempfile.mkstemp(suffix=".js")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(harness)
            r = subprocess.run([node, path], capture_output=True, text=True,
                               timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr[:2000])
            got = json.loads(r.stdout.strip().splitlines()[-1])
        finally:
            os.unlink(path)
        self.assertIn("&lt;img", got["esc"])
        self.assertIn("&#39;", got["esc"])
        self.assertIn("&quot;", got["esc"])
        self.assertIn("&amp;", got["esc"])
        self.assertNotIn("<img", got["esc"])
        self.assertNotIn("<img", got["news"])
        self.assertIn("&lt;img", got["news"])
        self.assertIn("hl-reset", got["news"])
        self.assertEqual(got["tco"], "Terra is back now")
        self.assertEqual(got["tcoLead"],
                         "https://t.co/Fgy0dBAHsJ has landed")
        self.assertEqual(got["jsq"], "a\\&#39;b\\\\c&lt;d&quot;e&amp;f")


class PanelI18nCoverageTest(unittest.TestCase):
    """Every L("key") used in the panel must exist in BOTH language dicts."""

    def test_all_keys_covered(self):
        import re as _re
        from codex_autoresume.control import PANEL_HTML
        m = _re.search(r"<script>(.*)</script>", PANEL_HTML, _re.S)
        js = m.group(1)
        used = set(_re.findall(r'L\("([A-Za-z0-9_]+)"\)', js))
        # parse each language dict
        missing = []
        for lang in ("zh", "en"):
            m2 = _re.search(lang + r':\{(.*?)\}\}', js, _re.S)
            assert m2, lang + " dict not found"
            keys = set(_re.findall(r'([A-Za-z0-9_]+):"', m2.group(1)))
            miss = sorted(used - keys - {"g_" + x for x in
                          ("usage_limited", "budget_limited", "active",
                           "paused", "blocked", "complete")}
                          - {"ocMap"} if False else used - keys)
            # g_* status keys are looked up dynamically (g_+status)
            miss = [k for k in miss if not k.startswith("g_")]
            missing += [lang + ":" + k for k in miss]
        self.assertEqual(missing, [],
                         "i18n keys used but not defined: %s" % missing)


class PanelUpdateUiTest(unittest.TestCase):
    """Red dot on the logo + confirmation modal for self-update."""

    def test_logo_is_the_update_button_with_a_dot(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('id="logoWrap"', PANEL_HTML)
        self.assertIn('id="logoBtn"', PANEL_HTML)
        self.assertIn('onclick="onLogo()"', PANEL_HTML)
        self.assertIn('id="updDot"', PANEL_HTML)
        self.assertIn('<div id="updOverlay"', PANEL_HTML)
        self.assertIn('id="updGo"', PANEL_HTML)
        self.assertRegex(PANEL_HTML, r"\.upddot\{[^}]*background:#ff4d4f")
        self.assertRegex(PANEL_HTML, r"\.logowrap\.upd \.upddot\{display:block\}")

    def test_update_requires_the_confirmed_api_call(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('api("/api/update",{confirm:true})', PANEL_HTML)
        self.assertIn("syncUpdateUi(s)", PANEL_HTML)

    def test_idle_logo_click_runs_a_forced_check(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('api("/api/update/check",{},15000)', PANEL_HTML)

    def test_update_strings_are_bilingual(self):
        from codex_autoresume.control import PANEL_HTML
        for key in ("updTitle", "updNote", "updGo", "updRestarting",
                    "updFailed", "updSlow", "logoTip", "updChecking",
                    "updCurrent", "updFound", "updCheckFail", "updOff",
                    "updCheckFailTip"):
            self.assertEqual(PANEL_HTML.count(key + ':'), 2, key)

    def test_failed_check_and_blocked_update_are_visible(self):
        from codex_autoresume.control import PANEL_HTML
        # the dot reflects any known update, even when preflight refuses
        self.assertIn(
            "var avail=!!(u&&u.available&&!u.in_progress);", PANEL_HTML)
        self.assertIn('wrap.classList.toggle("upd",avail)', PANEL_HTML)
        self.assertNotIn(
            "var show=!!(u&&u.available&&u.can_update", PANEL_HTML)
        self.assertIn('L("updCheckFailTip")', PANEL_HTML)

    def test_tooltip_reports_failure_and_blocked_reason(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = _fn(js, "syncUpdateUi") + r"""
var got={};
function L(k){return k+":"}
var window={};
var els={};
function getEl(id){
 if(!els[id]){
  var e={};
  Object.defineProperty(e,"title",{
   get:function(){return got.title},
   set:function(v){got.title=v}});
  e.classList={toggle:function(c,v){got.upd=v}};
  els[id]=e}
 return els[id]}
var document={getElementById:getEl};
syncUpdateUi({update:{available:false,can_update:false,in_progress:false,
  error:"offline"}});
var fail={title:got.title,upd:got.upd};
syncUpdateUi({update:{available:true,can_update:false,in_progress:false,
  latest:"0.3.62",reason:"dirty checkout"}});
var blocked={title:got.title,upd:got.upd};
syncUpdateUi({update:{available:true,can_update:true,in_progress:false,
  latest:"0.3.62",reason:""}});
var ok={title:got.title,upd:got.upd};
console.log(JSON.stringify({fail:fail,blocked:blocked,ok:ok}));
"""
        got = _run_node(harness)
        self.assertEqual(
            got["fail"], {"title": "updCheckFailTip:", "upd": False})
        self.assertEqual(
            got["blocked"],
            {"title": "updTip:0.3.62 · dirty checkout", "upd": True})
        self.assertEqual(
            got["ok"], {"title": "updTip:0.3.62", "upd": True})


class PanelDropdownTest(unittest.TestCase):
    """Native <select> is gone; the custom menu must survive the 15s poll."""

    def test_no_native_select_left(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertNotIn("<select", PANEL_HTML)
        self.assertNotIn("</select>", PANEL_HTML)
        self.assertNotIn("modelOpts", PANEL_HTML)
        self.assertNotIn("<datalist", PANEL_HTML)
        for token in (".ddbtn{", ".ddmenu{", ".ddopt{", ".dd.open .ddmenu{",
                      "function ddToggle(", "function ddPick("):
            self.assertIn(token, PANEL_HTML)

    def test_refresh_never_rebuilds_under_open_menu_or_typing(self):
        from codex_autoresume.control import PANEL_HTML
        js = _panel_js()
        self.assertIn('b.querySelector(".dd.open")', js)
        self.assertIn('a.tagName==="INPUT"', js)
        self.assertIn("var blocked=stale||threadsInteractive()||window.__pressing", js)
        self.assertIn("if(rows!==threadsSig){", js)
        # the guarded assignment is the one that writes the rows
        body = _fn(js, "refresh")
        self.assertIn("threadsInteractive()", body)

    def test_setT_patches_in_place_without_full_refresh(self):
        js = _panel_js()
        body = _fn(js, "setT")
        self.assertNotIn('toast(L("upd"));refresh()', body)
        self.assertIn('classList.toggle("guard"', body)
        self.assertIn('if("priority" in o)', body)

    def test_hover_highlight_is_accent_tinted(self):
        from codex_autoresume.control import PANEL_HTML
        m = re.search(r"\.ddopt:hover[^{]*\{([^}]*)\}", PANEL_HTML, re.S)
        self.assertTrue(m, "no .ddopt:hover rule")
        body = m.group(1)
        # --glass-btn is near-white in the light theme, so hovering looked
        # identical to the menu surface; the highlight must be an accent tint.
        self.assertNotIn("--glass-btn", body)
        self.assertIn("rgba(var(--accent-rgb),.11)", body)
        self.assertIn("rgba(var(--accent-rgb),.36)", body)

    def test_priority_control_is_compact_and_bilingual(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn("ddPick(this,\\'priority\\')", PANEL_HTML)
        self.assertIn('class="ctl dd prio', PANEL_HTML)
        self.assertIn('L("tipPrio")', PANEL_HTML)
        for key in ("tipPrio", "prioTop", "contOK"):
            self.assertEqual(PANEL_HTML.count(key + ":"), 2, key)

    def test_dd_pick_sets_value_label_and_payload(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        js = _panel_js()
        harness = _fn(js, "ddPick") + r"""
function El(cls){
 this.className=cls;
 this._cls=cls.split(" ");
 var self=this;
 this.classList={
  contains:function(c){return self._cls.indexOf(c)>=0},
  add:function(c){if(self._cls.indexOf(c)<0)self._cls.push(c)},
  remove:function(c){self._cls=self._cls.filter(function(x){return x!==c})},
  toggle:function(c,on){on?this.add(c):this.remove(c)}};
 this.attrs={};this.children=[];this.textContent="";
}
El.prototype.getAttribute=function(k){return this.attrs[k]};
El.prototype.setAttribute=function(k,v){this.attrs[k]=v};
El.prototype.closest=function(sel){
 var n=this;var want=sel.replace(".","");
 while(n){if(n.classList&&n.classList.contains(want))return n;n=n.parentNode}
 return null};
El.prototype.querySelector=function(sel){
 var self=this;var out=null;
 (function walk(n){if(out)return;if(n!==self&&n.classList&&
   n.classList.contains(sel.replace(".",""))){out=n;return}
  (n.children||[]).forEach(walk)})(self);
 return out};
El.prototype.querySelectorAll=function(sel){
 var self=this;var out=[];
 (function walk(n){if(n!==self&&n.classList&&
   n.classList.contains(sel.replace(".",""))){out.push(n)}
  (n.children||[]).forEach(walk)})(self);
 return out};
var dd=new El("dd open"),menu=new El("ddmenu"),btn=new El("ddbtn");
var o0=new El("ddopt sel"),o2=new El("ddopt");
o0.setAttribute("data-v","0");o0.setAttribute("data-l","P0");o0.textContent="✓P0";
o2.setAttribute("data-v","2");o2.setAttribute("data-l","P2");o2.textContent="✓P2";
dd.setAttribute("data-tid","t1");btn.textContent="P0";
dd.children=[btn,menu];menu.children=[o0,o2];
btn.parentNode=dd;menu.parentNode=dd;o0.parentNode=menu;o2.parentNode=menu;
var payload=null;
function setT(id,o){payload={id:id,o:o}}
ddPick(o2,"priority");
console.log(JSON.stringify({payload:payload,label:btn.textContent,
 open:dd.classList.contains("open"),sel0:o0.classList.contains("sel"),
 sel2:o2.classList.contains("sel")}));
"""
        got = _run_node(harness)
        self.assertEqual(got["payload"], {"id": "t1", "o": {"priority": "2"}})
        self.assertEqual(got["label"], "P2")
        self.assertFalse(got["open"])
        self.assertFalse(got["sel0"])
        self.assertTrue(got["sel2"])


class PanelNewsScrollHoldTest(unittest.TestCase):
    """Reading older news must survive the 15s poll with no rollback at all."""

    def test_news_box_is_persistent_across_refreshes(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('onscroll="newsScroll(this)"', PANEL_HTML)
        self.assertIn('onwheel="newsInput()"', PANEL_HTML)
        self.assertIn("newsHold=Date.now()+NEWS_HOLD_MS", PANEL_HTML)
        self.assertIn("if(Date.now()-newsUserAt>500){return}", PANEL_HTML)
        self.assertIn("NEWS_HOLD_MS=60000", PANEL_HTML)
        # polling replaces rows in place and only re-follows after the hold
        self.assertIn("if(rows!==newsSig){newsSig=rows;nb.innerHTML=rows}",
                      PANEL_HTML)
        self.assertIn("if(Date.now()>=newsHold&&!newsAtBottom(nb)){",
                      PANEL_HTML)
        self.assertEqual(PANEL_HTML.count("nb.scrollTop="), 1)
        self.assertNotIn("newsRestore", PANEL_HTML)
        # the whole hinfo must never be rebuilt: that destroyed #newsbox
        self.assertNotIn("hinfo.innerHTML", PANEL_HTML)
        self.assertIn('id="hrows"', PANEL_HTML)
        self.assertIn('id="newsHost"', PANEL_HTML)

    def test_reading_position_is_never_rewritten(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = ("var newsHold=0,newsUserAt=0,newsSig=\"\",NEWS_HOLD_MS=60000;\n"
                   + _fn(js, "newsAtBottom") + "\n"
                   + _fn(js, "newsInput") + "\n"
                   + _fn(js, "newsScroll") + "\n"
                   + _fn(js, "hinfoParts") + "\n"
                   + _fn(js, "renderNews") + r"""
var now=1000000;Date.now=function(){return now};
var nodes={};
function El(id){
 var self=this;self.id=id;self.clientHeight=100;self._sh=100;self._st=0;
 self._html="";self.textContent="";self.__sets=0;
 Object.defineProperty(self,"scrollHeight",{get:function(){return self._sh}});
 Object.defineProperty(self,"scrollTop",{
  get:function(){return self._st},
  set:function(v){self._st=Math.max(0,Math.min(v,self._sh-self.clientHeight))}});
 Object.defineProperty(self,"innerHTML",{
  get:function(){return self._html},
  set:function(v){
   self._html=v;self.__sets++;
   if(id==="hinfo"){
    nodes.hrows=new El("hrows");nodes.newsHost=new El("newsHost")}
   else if(id==="newsHost"){
    if(v.indexOf('id="newsbox"')>=0){
     nodes.newsbox=new El("newsbox");
     nodes.newsKv=new El("newsKv");
     nodes.newsWin=new El("newsWin")}
    else{nodes.newsbox=null}}
   else if(id==="newsbox"){
    var n=(v.match(/class="nl"/g)||[]).length;
    self._sh=n>0?50*n:100;
    if(self._st>self._sh-self.clientHeight){
     self._st=self._sh-self.clientHeight}}}
 });
}
nodes.hinfo=new El("hinfo");
var document={getElementById:function(id){return nodes[id]||null}};
function L(k){return k}
function esc(s){return String(s)}
function hlNews(s){return s}
function stripTco(s){return s}
function fmtPostAt(){return "T"}
function news(n){
 var a=[];for(var i=0;i<n;i++){a.push({at:"2026-10-29T0"+i+":00:00Z",text:"item "+i})}
 return {announcement:null,news_log:a}}
renderNews(news(5));
var first=nodes.newsbox,st0=first.scrollTop;
first.scrollTop=153;newsScroll(first);
var holdEcho=newsHold;
newsInput();first.scrollTop=50;newsScroll(first);var hold1=newsHold;
now=1015000;renderNews(news(10));
var sameNode=nodes.newsbox===first;
var holdAfterRender=newsHold;
var stReading=first.scrollTop,sh10=first.scrollHeight;
var setsReading=first.__sets;
now=1016000;renderNews(news(10));
var stNoOp=first.scrollTop,setsNoOp=first.__sets;
newsInput();first.scrollTop=90;newsScroll(first);var holdExtended=newsHold;
now=1130000;renderNews(news(10));
var stFollowed=first.scrollTop,setsFollowed=first.__sets;
newsInput();first.scrollTop=150;newsScroll(first);var hold2=newsHold;
now=1145000;renderNews(news(12));
var stHeldNow=first.scrollTop,sets12=first.__sets;
newsInput();first.scrollTop=first.scrollHeight;newsScroll(first);
var hold3=newsHold;
renderNews(news(12));
var stBottom=first.scrollTop,setsBottom=first.__sets;
renderNews({announcement:null,news_log:[]});
var hostCleared=nodes.newsHost.innerHTML===""&&!nodes.newsbox;
var holdCleared=newsHold===0;
nodes.hinfo.innerHTML="<div>err</div>";
renderNews(news(3));
var recovered=!!nodes.newsbox&&nodes.newsbox.scrollTop===50;
console.log(JSON.stringify({st0:st0,holdEcho:holdEcho,hold1:hold1,
 sameNode:sameNode,holdAfterRender:holdAfterRender,stReading:stReading,
 sh10:sh10,setsReading:setsReading,stNoOp:stNoOp,setsNoOp:setsNoOp,
 holdExtended:holdExtended,stFollowed:stFollowed,
 setsFollowed:setsFollowed,hold2:hold2,stHeldNow:stHeldNow,
 sets12:sets12,hold3:hold3,stBottom:stBottom,setsBottom:setsBottom,
 hostCleared:hostCleared,holdCleared:holdCleared,recovered:recovered}));
""")
        got = _run_node(harness)
        self.assertEqual(got["st0"], 150)
        self.assertEqual(got["holdEcho"], 0)
        self.assertEqual(got["hold1"], 1060000)
        self.assertTrue(got["sameNode"])
        self.assertEqual(got["holdAfterRender"], 1060000)
        self.assertEqual(got["stReading"], 50)
        self.assertEqual(got["sh10"], 500)
        self.assertEqual(got["setsReading"], 2)
        self.assertEqual(got["stNoOp"], 50)
        self.assertEqual(got["setsNoOp"], 2)
        self.assertEqual(got["holdExtended"], 1076000)
        self.assertEqual(got["stFollowed"], 400)
        self.assertEqual(got["setsFollowed"], 2)
        self.assertEqual(got["hold2"], 1190000)
        self.assertEqual(got["stHeldNow"], 150)
        self.assertEqual(got["sets12"], 3)
        self.assertEqual(got["hold3"], 0)
        self.assertEqual(got["stBottom"], 500)
        self.assertEqual(got["setsBottom"], 3)
        self.assertTrue(got["hostCleared"])
        self.assertTrue(got["holdCleared"])
        self.assertTrue(got["recovered"])


class PanelUpdateCheckTest(unittest.TestCase):
    """Logo click: red dot opens the modal, otherwise force a fresh check."""

    def test_logo_click_paths(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = _fn(js, "onLogo") + r"""
var calls=[];
var mode="update";
function L(k){return k+":"}
function toast(m,ms){calls.push(["toast",m])}
function openUpdate(){calls.push(["open"])}
function syncUpdateUi(s){calls.push(["sync",s.update.latest])}
function api(p,o,ms){
 calls.push(["api",p,ms]);
 var u={enabled:true,current:"0.3.53",latest:"0.3.54",available:true,
  can_update:true,in_progress:false,error:"",reason:""};
 if(mode==="current"){u.latest="0.3.53";u.available=false;u.can_update=false}
 if(mode==="error"){u.latest=null;u.available=false;u.can_update=false;
  u.error="offline"}
 return Promise.resolve({update:u})
}
var window={__s:{update:{enabled:true,available:false,can_update:false,
 in_progress:false}}};
function reset(){calls=[];
 window.__s.update={enabled:true,available:false,can_update:false,
  in_progress:false}}
onLogo();
setTimeout(function(){
 var found=calls.slice();
 reset();mode="current";onLogo();
 setTimeout(function(){
  var current=calls.slice();
  reset();mode="error";onLogo();
  setTimeout(function(){
   var failed=calls.slice();
   reset();
   window.__s.update={enabled:true,available:true,can_update:true,
    in_progress:false,latest:"9.9.9"};
   onLogo();
   console.log(JSON.stringify({found:found,current:current,
    failed:failed,reddot:calls.slice()}));
  },10);
 },10);
},10);
"""
        got = _run_node(harness)
        found = got["found"]
        self.assertIn(["api", "/api/update/check", 15000], found)
        self.assertTrue(any(c[0] == "toast" and c[1].startswith("updChecking:")
                            for c in found))
        self.assertIn(["sync", "0.3.54"], found)
        self.assertIn(["open"], found)
        current = got["current"]
        self.assertIn(["toast", "updCurrent:0.3.53"], current)
        self.assertNotIn(["open"], current)
        failed = got["failed"]
        self.assertIn(["toast", "updCheckFail:offline"], failed)
        self.assertNotIn(["open"], failed)
        # with a red dot the logo opens the modal without touching the network
        self.assertEqual(got["reddot"], [["open"]])


class PanelDragTest(unittest.TestCase):
    """Cards follow the pointer; siblings shift live; no ghost, no snap."""

    def test_pointer_drag_replaces_html5_ghost(self):
        from codex_autoresume.control import PANEL_HTML
        js = _panel_js()
        self.assertNotIn("setDragImage", js)
        self.assertNotIn("draggable", js.lower())
        self.assertNotIn("dropbefore", js)
        self.assertNotIn("dropafter", js)
        self.assertNotIn("dataTransfer", js)
        self.assertIn('document.addEventListener("pointerdown",onGripDown', js)
        self.assertIn('if(e.key!=="Escape"', js)
        self.assertIn("touch-action:none", PANEL_HTML)
        self.assertIn(".tcard.drag-card{position:fixed!important", PANEL_HTML)
        self.assertIn('ph.className="dragph"', js)
        self.assertIn("function dragTick(", js)
        # tall cards swap on a half-slot of travel: the leading edge in the
        # direction of travel is compared with the sibling centre
        update = _fn(js, "updateDragTarget")
        self.assertIn("var refY=st.dir>0?bottom:(st.dir<0?top:cy);", update)
        self.assertIn("var frac=st.dir>0?0.4:(st.dir<0?0.6:0.5);", update)
        self.assertIn("refY<r.top+r.height*frac", update)
        self.assertIn("if(!anchor&&newPin&&split)anchor=split;", update)
        self.assertNotIn("split.nextElementSibling}", update)
        self.assertIn("dir:0", js)
        self.assertIn("st.dir=1", _fn(js, "onGripMove"))
        self.assertIn("st.dir=1", _fn(js, "onGripUp"))

    def test_siblings_shift_live_and_card_settles_without_rebuild(self):
        from codex_autoresume.control import PANEL_HTML
        js = _panel_js()
        flip = _fn(js, "flipCards")
        self.assertIn("getBoundingClientRect", flip)
        self.assertIn("animEl(", flip)
        drop = _fn(js, "dropDrag")
        self.assertIn("placeDragCard(st)", drop)
        self.assertIn('if(r&&r.error){toast(r.error);refreshSoon()}', drop)
        self.assertNotIn("refresh()}).then", drop)
        settle = _fn(js, "placeDragCard")
        self.assertIn("box.insertBefore(card,ph)", settle)
        self.assertIn("duration:DRAG_ANIM", settle)
        self.assertIn("getBoundingClientRect", settle)
        # the gap is a real flow element, so followers reflow on drop
        self.assertIn(".dragph{", PANEL_HTML)

    def test_pin_flips_optimistically_with_pop_and_slide(self):
        from codex_autoresume.control import PANEL_HTML
        js = _panel_js()
        body = _fn(js, "togglePin")
        self.assertIn("pinPop(btn)", body)
        self.assertIn("flipCards(", body)
        self.assertIn("/api/threads/reorder", body)
        self.assertNotIn("refresh()}).then", body)
        pop = _fn(js, "pinPop")
        self.assertIn("scale(.55)", pop)
        self.assertIn("cubic-bezier(.34,1.56,.64,1)", pop)
        self.assertIn(".tcard .pinbtn{transition:opacity .15s ease",
                      PANEL_HTML)

    def test_optimistic_order_matches_the_server_rule(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = "var ORDER_HOLD=3600;\n" + "\n".join([
            _fn(js, "uiRecent"), _fn(js, "groupOrder"),
            _fn(js, "orderedThreads")]) + r"""
var NOW=Date.now()/1000;
var window={__s:{threads:[
 {id:"a",ui_pin:true,ui_order:20,updated_ms:5,ui_order_at:NOW-10},
 {id:"b",ui_pin:true,ui_order:10,updated_ms:1},
 {id:"c",ui_pin:true,ui_order:null,updated_ms:9},
 {id:"d",ui_pin:false,ui_order:null,updated_ms:30},
 {id:"e",ui_pin:false,ui_order:null,updated_ms:20},
 {id:"f",ui_pin:false,ui_order:5,updated_ms:2},
 {id:"g",ui_pin:false,ui_order:15,updated_ms:100,ui_order_at:NOW-10},
 {id:"h",ui_pin:false,ui_order:25,updated_ms:50}
]}};
console.log(JSON.stringify(orderedThreads().map(function(t){return t.id})));
"""
        got = _run_node(harness)
        # c is never placed -> top of pinned; a is held at its rank despite
        # recency; g is held so h (more recent) cannot pass it
        self.assertEqual(got, ["c", "b", "a", "d", "e", "h", "g", "f"])

    def test_expired_hold_rejoins_recency(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = "var ORDER_HOLD=3600;\n" + "\n".join([
            _fn(js, "uiRecent"), _fn(js, "groupOrder"),
            _fn(js, "orderedThreads")]) + r"""
var NOW=Date.now()/1000;
var window={__s:{threads:[
 {id:"a",ui_pin:true,ui_order:20,updated_ms:5,ui_order_at:NOW-4000},
 {id:"b",ui_pin:true,ui_order:10,updated_ms:1},
 {id:"c",ui_pin:true,ui_order:null,updated_ms:9},
 {id:"d",ui_pin:false,ui_order:null,updated_ms:30},
 {id:"e",ui_pin:false,ui_order:null,updated_ms:20},
 {id:"f",ui_pin:false,ui_order:5,updated_ms:2},
 {id:"g",ui_pin:false,ui_order:15,updated_ms:100,ui_order_at:NOW-4000},
 {id:"h",ui_pin:false,ui_order:25,updated_ms:50}
]}};
console.log(JSON.stringify(orderedThreads().map(function(t){return t.id})));
"""
        got = _run_node(harness)
        self.assertEqual(got, ["c", "a", "b", "d", "e", "g", "h", "f"])

    def test_reorder_sends_the_moved_card_for_the_hold(self):
        from codex_autoresume.control import PANEL_HTML
        drop = _fn(_panel_js(), "dropDrag")
        self.assertIn("moved:[st.id]", drop)
        self.assertIn("ui_order_at=Date.now()/1000", drop)
        pin = _fn(_panel_js(), "togglePin")
        self.assertIn("moved:[id]", pin)
        self.assertIn("ui_order_at=Date.now()/1000", pin)


class PanelGuardOffBadgeTest(unittest.TestCase):
    """Auto-resume off must not echo Codex's quota status as guard state."""

    @staticmethod
    def _stub():
        return r"""
var I18N={en:{phWatching:"Watching",phQuota:"Waiting for quota",
 phCapacity:"Waiting for capacity",phBudget:"Waiting for budget",
 phBlocked:"Blocked",phRunning:"Running",phDelivered:"Resumed",
 phStage:"Stage done",phCompleted:"Completed",phPaused:"Paused",
 phStopped:"Stopped",phOff:"Auto-resume off",
 phTipWatching:"",phTipOff:"auto-resume is off",phTipQuota:"",
 phTipCapacity:"",phTipBudget:"",phTipBlocked:"",phTipRunning:"",
 phTipDelivered:"",phTipStage:"",phTipCompleted:"",phTipDoneOff:"done-off",
 phTipGoalPaused:"",phTipPaused:"",phTipStopped:"",
 stRunning:"running",stWaiting:"waiting"}};
function L(k){return I18N.en[k]||k}
function esc(s){return String(s)}
function gstat(x){return I18N.en["g_"+x]||x}
"""

    def test_guard_off_shows_off_instead_of_goal_status(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = (self._stub() + _fn(js, "phaseInfo")
                   + _fn(js, "badgesHtml") + r"""
var cases={
 offQuota:badgesHtml({guard:false,phase:"",goal_status:"usage_limited"}),
 offStalePhase:badgesHtml({guard:false,phase:"waiting",
  phase_reason:"quota",goal_status:"usage_limited"}),
 onQuota:badgesHtml({guard:true,phase:"waiting",
  phase_reason:"quota",goal_status:"usage_limited"}),
 offComplete:badgesHtml({guard:false,phase:"",goal_status:"complete"}),
 offStopped:badgesHtml({guard:false,phase:"stopped",goal_status:null}),
 offPlain:badgesHtml({guard:false,phase:"",goal_status:null,
  is_goal:false,run:null})
};
console.log(JSON.stringify(cases));
""")
        got = _run_node(harness)
        self.assertIn("Auto-resume off", got["offQuota"])
        self.assertNotIn("usage_limited", got["offQuota"])
        self.assertNotIn("quota-limited", got["offQuota"])
        self.assertIn("Auto-resume off", got["offStalePhase"])
        self.assertNotIn("Waiting for quota", got["offStalePhase"])
        self.assertIn("Waiting for quota", got["onQuota"])
        self.assertNotIn("Auto-resume off", got["onQuota"])
        self.assertIn("Completed", got["offComplete"])
        self.assertIn("Stopped", got["offStopped"])
        self.assertEqual(got["offPlain"], "")

    def test_toggle_repaints_the_badge_immediately(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = (self._stub() + _fn(js, "phaseInfo")
                   + _fn(js, "badgesHtml") + _fn(js, "setT") + r"""
var t={id:"t1",title:"goal",is_goal:true,goal_status:"usage_limited",
 guard:true,phase:"waiting",phase_reason:"quota",run:null};
var window={__s:{threads:[t]}};
function api(){return Promise.resolve({})}
function toast(){}
function refresh(){}
var badges={innerHTML:"seed"};
var cls={guard:null};
var card={classList:{toggle:function(c,v){cls[c]=v}},
 querySelector:function(s){return s===".tbadges"?badges:null}};
var document={getElementById:function(id){return id==="tc_t1"?card:null}};
setT("t1",{guard:false});
setTimeout(function(){
 var off={phase:t.phase,guard:t.guard,badge:badges.innerHTML,cls:cls.guard};
 setT("t1",{guard:true});
 setTimeout(function(){
  console.log(JSON.stringify({off:off,
   on:{phase:t.phase,guard:t.guard,badge:badges.innerHTML,cls:cls.guard}}));
 },10);
},10);
""")
        got = _run_node(harness)
        self.assertFalse(got["off"]["guard"])
        self.assertEqual(got["off"]["phase"], "")
        self.assertIn("Auto-resume off", got["off"]["badge"])
        self.assertNotIn("Waiting for quota", got["off"]["badge"])
        self.assertFalse(got["off"]["cls"])
        self.assertTrue(got["on"]["guard"])
        self.assertEqual(got["on"]["phase"], "watching")
        self.assertIn("Watching", got["on"]["badge"])

    def test_badge_builder_is_shared_by_render_and_toggle(self):
        js = _panel_js()
        self.assertIn("var badges=badgesHtml(t);", js)
        self.assertIn("tb.innerHTML=badgesHtml(t)", js)
        self.assertIn('if(!t.guard&&p!=="stopped")', _fn(js, "phaseInfo"))


class PanelCreditFeedbackTest(unittest.TestCase):
    """The Credits switch must say whether it can act right now."""

    def test_states_are_mapped_and_bilingual(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('var cm={armed:"creditArmed",no_credits:"creditNoCard"',
                      PANEL_HTML)
        self.assertIn('toast(cm?L(cm):L("upd"))', PANEL_HTML)
        self.assertIn('if(cs==="redeeming")setTimeout(refresh,1500)',
                      PANEL_HTML)
        for key in ("creditArmed", "creditNoCard", "creditNotWaiting",
                    "creditRedeeming", "creditPending", "creditOff"):
            self.assertEqual(PANEL_HTML.count(key + ":"), 2,
                             key + " must exist in both language dicts")


class PanelAppHoldBadgeTest(unittest.TestCase):
    """Waiting-for-app is its own badge, not 'waiting for quota'."""

    def test_app_reason_is_mapped_and_bilingual(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('if(r==="app")return{label:L("phApp")', PANEL_HTML)
        self.assertEqual(PANEL_HTML.count("phApp:"), 2)
        self.assertEqual(PANEL_HTML.count("phTipApp:"), 2)


class PanelEventLogTest(unittest.TestCase):
    """News box gains a 7-day guard log view; news itself stays 48h."""

    def test_toggle_and_log_view(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('id="nlLog"', PANEL_HTML)
        self.assertIn("setNewsView", PANEL_HTML)
        self.assertIn("event_log", PANEL_HTML)
        for key in ("logs:", "logWin:", "logEmpty:", "newsEmpty:"):
            self.assertEqual(PANEL_HTML.count(key), 2, key + " in both dicts")


class PanelEventLogRenderTest(unittest.TestCase):
    """The Log view renders guard events; News stays its own view."""

    def test_log_and_news_views_render(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = _panel_js()
        harness = ("var newsHold=0,newsUserAt=0,newsSig=\"\",NEWS_HOLD_MS=60000;\n"
                   "var newsView=\"log\",LNG=\"en\";\n"
                   + _fn(js, "newsAtBottom") + "\n"
                   + _fn(js, "newsInput") + "\n"
                   + _fn(js, "newsScroll") + "\n"
                   + _fn(js, "hinfoParts") + "\n"
                   + _fn(js, "evCls") + "\n"
                   + _fn(js, "fmtLogAt") + "\n"
                   + _fn(js, "renderNews") + r"""
var nodes={};
function El(id){var self=this;self.id=id;self.clientHeight=100;self._sh=100;
 self._st=0;self._html="";self.textContent="";self.className="";
 Object.defineProperty(self,"scrollHeight",{get:function(){return self._sh}});
 Object.defineProperty(self,"scrollTop",{get:function(){return self._st},
  set:function(v){self._st=v}});
 Object.defineProperty(self,"innerHTML",{get:function(){return self._html},
  set:function(v){self._html=v;
   if(id==="hinfo"){nodes.hrows=new El("hrows");nodes.newsHost=new El("newsHost")}
   else if(id==="newsHost"&&v.indexOf('id="newsbox"')>=0){
    nodes.newsbox=new El("newsbox");nodes.newsKv=new El("newsKv");
    nodes.newsWin=new El("newsWin");nodes.nlNews=new El("nlNews");
    nodes.nlLog=new El("nlLog")}}})}
nodes.hinfo=new El("hinfo");
var document={getElementById:function(id){return nodes[id]||null}};
var L=function(k){return({news:"News",logs:"Log",logWin:"last 7 days",
 newsWin:"last 48h",logEmpty:"No log entries yet",
 newsEmpty:"No news in the 48h",postAt:"post time"})[k]||k};
function esc(s){return String(s)}
function hlNews(s){return s}
function stripTco(s){return s}
function fmtPostAt(){return "PT"}
var ev={at:"2026-12-05T21:00:00+08:00",kind:"credit_consumed",
 zh:"已消耗 1 张",en:"Spent one reset credit"};
renderNews({news_log:[],event_log:[ev]});
var logHtml=nodes.newsbox.innerHTML;
var logWin=nodes.newsWin.textContent;
var logOn=nodes.nlLog.className,logOff=nodes.nlNews.className;
newsView="news";
renderNews({news_log:[{at:"2026-12-05T00:00:00Z",text:"hello"}],
 event_log:[ev]});
var newsHtml=nodes.newsbox.innerHTML;
var newsWin=nodes.newsWin.textContent;
var newsOn=nodes.nlNews.className;
console.log(JSON.stringify({logHtml:logHtml,logWin:logWin,logOn:logOn,
 logOff:logOff,newsHtml:newsHtml,newsWin:newsWin,newsOn:newsOn}));
""")
        got = _run_node(harness)
        self.assertIn("Spent one reset credit", got["logHtml"])
        self.assertIn('class="nl ev"', got["logHtml"])
        self.assertIn("et acc", got["logHtml"])
        self.assertEqual(got["logWin"], "last 7 days")
        self.assertEqual(got["logOn"], "on")
        self.assertEqual(got["logOff"], "")
        self.assertIn("hello", got["newsHtml"])
        self.assertNotIn("Spent one", got["newsHtml"])
        self.assertEqual(got["newsWin"], "last 48h")
        self.assertEqual(got["newsOn"], "on")


class PanelCardCreditsTest(unittest.TestCase):
    def test_cards_patch_credits_in_place(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertIn('class="ccred"', PANEL_HTML)
        self.assertIn("function patchCardCredits", PANEL_HTML)
        self.assertIn("patchCardCredits(s)", PANEL_HTML)


class PanelCardClickGuardTest(unittest.TestCase):
    """A poll must not replace card nodes mid-click or on identical content."""

    def test_rebuild_guards(self):
        from codex_autoresume.control import PANEL_HTML
        for s in ("threadsSig", "__pressing", "__interactUntil",
                  "rows!==threadsSig", "THREADS_HOLD_MS"):
            self.assertIn(s, PANEL_HTML)


class PanelAccountBadgeTest(unittest.TestCase):
    def test_other_account_badge_and_source(self):
        from codex_autoresume.control import PANEL_HTML
        self.assertEqual(PANEL_HTML.count("acctOther:"), 2)
        self.assertEqual(PANEL_HTML.count("acctOtherTip:"), 2)
        self.assertIn("t.other_account?", PANEL_HTML)
        self.assertIn('q.account?', PANEL_HTML)
