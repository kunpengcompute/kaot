#!/usr/bin/env python3
"""
WebUI i18n Tests - 测试KAOT WebUI的中英文双语切换功能
包括：语言包一致性、翻译函数、模板/脚本词条引用、配置文件英文字段、
语言切换路由、各页面双语渲染、后端提示信息、前端t()函数
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import pytest
import yaml

PROJECT_ROOT = Path(__file__).parent.parent.parent
WEBUI_DIR = PROJECT_ROOT / "webui"
LOCALES_DIR = WEBUI_DIR / "locales"
TEMPLATES_DIR = WEBUI_DIR / "templates"
APP_JS = WEBUI_DIR / "static" / "app.js"
CONFIG_FILE = WEBUI_DIR / "webui_config.yaml"

sys.path.insert(0, str(WEBUI_DIR))

import i18n  # noqa: E402

CJK = re.compile(r"[一-鿿]")
PLACEHOLDER = re.compile(r"\{(\w+)\}")
# 配置文件中需要提供英文版本的展示字段
LOCALIZED_FIELDS = ["display_name", "description", "title", "label", "placeholder", "configfile_hint"]
# 语言切换按钮上的中文名称是唯一允许出现在英文页面中的中文
LANGUAGE_LABEL = "中文"


def load_config() -> Dict:
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def all_page_urls() -> List[str]:
    """遍历配置文件生成所有页面URL（场景、每个调优项、每个加速库）"""
    config = load_config()
    urls = ["/", "/config", "/library", "/tasks"]
    for scenario_name, scenario in config["scenarios"].items():
        urls.append(f"/scenario/{scenario_name}")
        urls.extend(f"/feature/{scenario_name}/{feat['name']}" for feat in scenario["features"])
    urls.extend(f"/library/{lib_name}" for lib_name in config.get("libraries", {}))
    return urls


def strip_i18n_script(html: str) -> str:
    return re.sub(r"<script>window\.KAOT_I18N.*?</script>", "", html, flags=re.S)


def chinese_fragments(html: str) -> set:
    fragments = set(re.findall(r"[一-鿿][^<>\"]*", strip_i18n_script(html)))
    return fragments - {LANGUAGE_LABEL}


@pytest.fixture
def flask_app():
    try:
        from app import app
    except Exception as e:
        pytest.skip(f"无法加载Flask应用: {e}")
    app.testing = True
    return app


@pytest.fixture
def client(flask_app):
    """每个测试使用新的客户端，避免语言Cookie在测试间串扰"""
    return flask_app.test_client()


@pytest.fixture
def en_client(flask_app):
    client = flask_app.test_client()
    client.set_cookie(i18n.LANG_COOKIE, "en")
    return client


class TestLocaleCatalogs:
    """语言包一致性检查"""

    @pytest.fixture
    def catalogs(self) -> Dict[str, Dict[str, str]]:
        return {locale: i18n.load_catalog(locale) for locale in i18n.LANGUAGES}

    def test_locale_files_exist(self) -> None:
        """测试每种支持的语言都有语言包文件"""
        for locale in i18n.LANGUAGES:
            assert (LOCALES_DIR / f"{locale}.yaml").exists(), f"缺少语言包: {locale}.yaml"

    def test_default_locale_is_chinese(self) -> None:
        """测试默认语言为中文，保持原有界面行为"""
        assert i18n.DEFAULT_LOCALE == "zh"
        assert i18n.LANGUAGES["zh"]["html_lang"] == "zh-CN"

    def test_catalog_keys_match(self, catalogs) -> None:
        """测试中英文语言包的词条完全对应"""
        zh_keys, en_keys = set(catalogs["zh"]), set(catalogs["en"])
        assert zh_keys - en_keys == set(), f"英文语言包缺少词条: {sorted(zh_keys - en_keys)}"
        assert en_keys - zh_keys == set(), f"英文语言包多出词条: {sorted(en_keys - zh_keys)}"

    def test_catalog_values_not_empty(self, catalogs) -> None:
        """测试词条内容不为空"""
        for locale, catalog in catalogs.items():
            empty = [key for key, value in catalog.items() if not value.strip()]
            assert not empty, f"{locale}.yaml存在空词条: {empty}"

    def test_placeholders_match(self, catalogs) -> None:
        """测试中英文词条中的占位符一致"""
        for key, zh_text in catalogs["zh"].items():
            en_text = catalogs["en"].get(key, "")
            assert set(PLACEHOLDER.findall(zh_text)) == set(PLACEHOLDER.findall(en_text)), \
                f"词条 {key} 的占位符不一致: {zh_text!r} / {en_text!r}"

    def test_english_catalog_has_no_chinese(self, catalogs) -> None:
        """测试英文语言包中没有遗留中文"""
        leftovers = {key: value for key, value in catalogs["en"].items() if CJK.search(value)}
        assert not leftovers, f"英文语言包含有中文: {leftovers}"

    def test_js_catalog_only_contains_js_keys(self) -> None:
        """测试下发给浏览器的词条仅包含js分组"""
        for locale, messages in i18n.JS_CATALOGS.items():
            assert messages, f"{locale}的js词条为空"
            assert all(key.startswith(i18n.JS_KEY_PREFIX) for key in messages)


class TestTranslationHelpers:
    """i18n模块翻译函数测试"""

    def test_translate(self) -> None:
        """测试按语言翻译"""
        assert i18n.translate("zh", "nav.scenarios") == "场景"
        assert i18n.translate("en", "nav.scenarios") == "Scenarios"

    def test_translate_placeholders(self) -> None:
        """测试占位符替换"""
        assert i18n.translate("zh", "index.feature_count", count=5) == "5 个调优项"
        assert i18n.translate("en", "index.feature_count", count=5) == "Tuning items: 5"

    def test_translate_missing_placeholder_kept(self) -> None:
        """测试未传入的占位符原样保留"""
        assert i18n.translate("en", "index.feature_count") == "Tuning items: {count}"

    def test_translate_missing_key_returns_key(self) -> None:
        """测试不存在的词条返回key本身"""
        assert i18n.translate("en", "no.such_key") == "no.such_key"

    def test_translate_unknown_locale_uses_default(self) -> None:
        """测试不支持的语言回退到默认语言"""
        assert i18n.translate("fr", "nav.scenarios") == "场景"

    def test_missing_english_entry_falls_back_to_chinese(self, monkeypatch) -> None:
        """测试英文语言包缺失的词条回退到中文"""
        original = i18n.load_catalog

        def partial_catalog(locale):
            catalog = original(locale)
            if locale == "en":
                catalog.pop("nav.tasks")
            return catalog

        monkeypatch.setattr(i18n, "load_catalog", partial_catalog)
        catalogs = i18n._load_catalogs()
        assert catalogs["en"]["nav.tasks"] == "任务"
        assert catalogs["en"]["nav.scenarios"] == "Scenarios"

    @pytest.mark.parametrize("value,expected", [
        ("zh", "zh"), ("zh-CN", "zh"), ("zh_TW", "zh"), ("en", "en"), ("en-US", "en"),
        ("EN", "en"), ("fr", None), ("", None), (None, None),
    ])
    def test_normalize_locale(self, value, expected) -> None:
        """测试语言代码归一化"""
        assert i18n.normalize_locale(value) == expected

    def test_localize_field(self) -> None:
        """测试配置字段按语言取值及回退"""
        data = {"title": "禁用交换内存", "title_en": "Disable Swap", "description": "说明", "description_en": ""}
        assert i18n.localize(data, "title", "zh") == "禁用交换内存"
        assert i18n.localize(data, "title", "en") == "Disable Swap"
        assert i18n.localize(data, "description", "en") == "说明", "英文字段为空时应回退到中文"
        assert i18n.localize(data, "label", "en", default="fallback") == "fallback"

    def test_get_locale_outside_request(self) -> None:
        """测试请求上下文之外（如后台线程）使用默认语言"""
        assert i18n.get_locale() == i18n.DEFAULT_LOCALE
        assert i18n.gettext("nav.scenarios") == "场景"

    @pytest.mark.parametrize("target,expected", [
        ("/config", "/config"),
        ("/error?message=x", "/error?message=x"),
        ("/feature/common/disable_swap", "/feature/common/disable_swap"),
        ("//evil.com", None),
        ("/\\evil.com", None),
        ("https://evil.com/", None),
        ("javascript:alert(1)", None),
        ("config", None),
        ("/a\r\nSet-Cookie: x=1", None),
        ("", None),
        (None, None),
    ])
    def test_safe_redirect_target(self, target, expected) -> None:
        """测试语言切换跳转地址只允许站内路径"""
        assert i18n.safe_redirect_target(target) == expected


class TestTemplateKeys:
    """模板与脚本中引用的词条检查"""

    @pytest.fixture
    def catalog(self) -> Dict[str, str]:
        return i18n.load_catalog(i18n.DEFAULT_LOCALE)

    @pytest.fixture
    def templates(self) -> Dict[str, str]:
        return {p.name: p.read_text(encoding="utf-8") for p in TEMPLATES_DIR.glob("*.html")}

    def test_template_keys_exist(self, catalog, templates) -> None:
        """测试模板中 _() 引用的词条都存在"""
        for name, content in templates.items():
            for key in re.findall(r"_\(\s*'([^']+)'", content):
                assert key in catalog, f"{name} 引用了不存在的词条: {key}"

    def test_js_keys_exist(self, catalog, templates) -> None:
        """测试脚本中引用的 js 词条都存在"""
        sources = dict(templates, **{APP_JS.name: APP_JS.read_text(encoding="utf-8")})
        for name, content in sources.items():
            for key in re.findall(r"'(js\.\w+)'", content):
                assert key in catalog, f"{name} 引用了不存在的js词条: {key}"

    def test_js_function_only_uses_js_keys(self, templates) -> None:
        """测试 t() 只引用会下发给浏览器的 js 分组词条"""
        sources = dict(templates, **{APP_JS.name: APP_JS.read_text(encoding="utf-8")})
        for name, content in sources.items():
            for key in re.findall(r"\bt\(\s*'([^']+)'", content):
                assert key.startswith(i18n.JS_KEY_PREFIX), f"{name} 中 t('{key}') 不在js分组，浏览器中无法翻译"

    def test_no_hardcoded_chinese_in_templates(self, templates) -> None:
        """测试模板中不再有硬编码的中文文案"""
        for name, content in templates.items():
            lines = [line.strip() for line in content.splitlines() if CJK.search(line)]
            assert not lines, f"{name} 存在硬编码中文: {lines}"

    def test_all_keys_are_used(self, catalog, templates) -> None:
        """测试语言包中没有未被引用的词条"""
        sources = list(templates.values()) + [
            APP_JS.read_text(encoding="utf-8"),
            (WEBUI_DIR / "app.py").read_text(encoding="utf-8"),
            (WEBUI_DIR / "runner.py").read_text(encoding="utf-8"),
        ]
        referenced = set()
        for content in sources:
            referenced.update(re.findall(r"['\"]([a-z_]+\.[a-z0-9_]+)['\"]", content))
        unused = sorted(set(catalog) - referenced)
        assert not unused, f"语言包存在未使用的词条: {unused}"


class TestConfigTranslations:
    """webui_config.yaml 英文字段检查"""

    @staticmethod
    def _localizable_items(config: Dict):
        for scenario_name, scenario in config["scenarios"].items():
            yield scenario_name, scenario
            for feat in scenario["features"]:
                yield f"{scenario_name}/{feat['name']}", feat
                for param in feat.get("params", []):
                    yield f"{scenario_name}/{feat['name']}/{param['name']}", param
        for lib_name, lib in config.get("libraries", {}).items():
            yield lib_name, lib
            for param in lib.get("params", []):
                yield f"{lib_name}/{param['name']}", param

    def test_chinese_fields_have_english(self) -> None:
        """测试每个含中文的展示字段都有对应的英文字段"""
        problems = []
        for path, item in self._localizable_items(load_config()):
            for field in LOCALIZED_FIELDS:
                value = item.get(field)
                if not isinstance(value, str) or not CJK.search(value):
                    continue
                english = item.get(f"{field}_en")
                if not english:
                    problems.append(f"{path}.{field}_en 缺失")
                elif CJK.search(english):
                    problems.append(f"{path}.{field}_en 含有中文: {english}")
        assert not problems, "\n".join(problems)

    def test_configfile_example(self) -> None:
        """测试需要配置文件的场景提供与语言无关的路径示例，且与提示语一致"""
        for scenario_name, scenario in load_config()["scenarios"].items():
            if not scenario.get("requires_configfile"):
                continue
            example = scenario.get("configfile_example")
            assert example, f"{scenario_name} 缺少configfile_example"
            assert example in scenario["configfile_hint"]
            assert example in scenario["configfile_hint_en"]


class TestRunnerLocalization:
    """KAOTRunner 按语言返回配置信息"""

    @pytest.fixture
    def runner(self):
        try:
            from runner import KAOTRunner
            return KAOTRunner(str(CONFIG_FILE), base_dir=str(PROJECT_ROOT))
        except Exception as e:
            pytest.skip(f"无法加载KAOTRunner: {e}")

    def test_default_locale_returns_chinese(self, runner) -> None:
        """测试不指定语言时返回中文（与原有行为一致）"""
        scenario = next(s for s in runner.get_scenarios() if s["name"] == "common")
        assert scenario["display_name"] == "通用场景"

    def test_scenarios_in_english(self, runner) -> None:
        """测试场景列表英文"""
        config = load_config()
        for scenario in runner.get_scenarios(locale="en"):
            expected = config["scenarios"][scenario["name"]]
            assert scenario["display_name"] == expected["display_name_en"]
            assert scenario["description"] == expected["description_en"]

    def test_scenario_info_in_english(self, runner) -> None:
        """测试场景详情英文及路径示例"""
        info = runner.get_scenario_info("kingbase_database", locale="en")
        assert info["display_name"] == "Kingbase Database"
        assert not CJK.search(info["configfile_hint"])
        assert info["configfile_example"] == "/opt/Kingbase/ES/V8/data/kingbase.conf"

    def test_features_in_english(self, runner) -> None:
        """测试调优项列表英文"""
        for feature in runner.get_features("boundary_gateway_appliance", locale="en"):
            assert not CJK.search(feature["title"] + feature["description"]), feature

    def test_feature_info_in_english(self, runner) -> None:
        """测试调优项参数英文"""
        info = runner.get_feature_info("common", "config_nic_affinity", locale="en")
        assert info["title"] == "Configure NIC Affinity"
        param = info["params"][0]
        assert param["label"] == "NIC name"
        assert param["placeholder"] == "e.g. eth0, enp3s0"
        assert param["default"] == ""

    def test_feature_info_in_chinese(self, runner) -> None:
        """测试调优项参数中文"""
        info = runner.get_feature_info("common", "config_nic_affinity", locale="zh")
        assert info["title"] == "网卡亲和性配置"
        assert info["params"][0]["placeholder"] == "如: eth0, enp3s0"

    def test_libraries_in_english(self, runner) -> None:
        """测试加速库英文"""
        names = {lib["name"]: lib["display_name"] for lib in runner.get_libraries(locale="en")}
        assert names["bisheng_jdk_fusion"] == "BiSheng JDK Fusion"
        info = runner.get_library_info("boostkit_ksl", locale="en")
        assert info["params"][0]["label"] == "Package directory"


class TestLanguageSwitch:
    """语言切换路由与语言确定"""

    def test_default_language_is_chinese(self, client) -> None:
        """测试默认显示中文"""
        html = client.get("/").get_data(as_text=True)
        assert '<html lang="zh-CN">' in html
        assert "选择调优场景" in html

    def test_accept_language_does_not_override_default(self, client) -> None:
        """测试浏览器语言不影响默认语言，未主动切换时保持中文"""
        html = client.get("/", headers={"Accept-Language": "en-US,en;q=0.9"}).get_data(as_text=True)
        assert '<html lang="zh-CN">' in html

    def test_switch_to_english(self, client) -> None:
        """测试切换到英文：写入Cookie并跳回原页面"""
        response = client.get("/lang/en?next=/config")
        assert response.status_code == 302
        assert response.headers["Location"] == "/config"
        cookie = client.get_cookie(i18n.LANG_COOKIE)
        assert cookie is not None and cookie.value == "en"
        assert "HttpOnly" in response.headers["Set-Cookie"]
        assert "SameSite=Lax" in response.headers["Set-Cookie"]

        html = client.get("/config").get_data(as_text=True)
        assert '<html lang="en">' in html
        assert "Config Files" in html

    def test_switch_back_to_chinese(self, en_client) -> None:
        """测试从英文切换回中文"""
        en_client.get("/lang/zh?next=/")
        assert en_client.get_cookie(i18n.LANG_COOKIE).value == "zh"
        assert "选择调优场景" in en_client.get("/").get_data(as_text=True)

    def test_switch_keeps_query_string(self, client) -> None:
        """测试跳回原页面时保留查询参数"""
        response = client.get("/lang/en", query_string={"next": "/error?message=abc"})
        assert response.headers["Location"] == "/error?message=abc"

    @pytest.mark.parametrize("next_url", [None, "//evil.com", "https://evil.com", "/\\evil.com"])
    def test_switch_rejects_external_redirect(self, client, next_url) -> None:
        """测试切换语言不会跳转到站外地址"""
        query = {"next": next_url} if next_url is not None else {}
        response = client.get("/lang/en", query_string=query)
        assert response.status_code == 302
        assert response.headers["Location"] == "/"

    def test_unsupported_language_is_ignored(self, client) -> None:
        """测试不支持的语言不写入Cookie"""
        response = client.get("/lang/fr?next=/tasks")
        assert response.headers["Location"] == "/tasks"
        assert client.get_cookie(i18n.LANG_COOKIE) is None

    def test_invalid_cookie_falls_back_to_default(self, client) -> None:
        """测试Cookie中的语言无效时回退到默认语言"""
        client.set_cookie(i18n.LANG_COOKIE, "fr")
        assert '<html lang="zh-CN">' in client.get("/").get_data(as_text=True)

    def test_switch_links_on_page(self, en_client) -> None:
        """测试导航栏切换按钮：当前语言高亮，链接带回当前页面"""
        html = en_client.get("/config").get_data(as_text=True)
        switch = re.search(r'<div class="lang-switch".*?</div>', html, re.S).group(0)
        assert 'href="/lang/zh?next=/config"' in switch
        assert 'href="/lang/en?next=/config"' in switch
        active = re.findall(r'class="lang-option active"[^>]*>([^<]+)<', switch)
        assert active == ["EN"]

    def test_js_catalog_injected(self, en_client) -> None:
        """测试页面向浏览器注入当前语言的js词条"""
        html = en_client.get("/").get_data(as_text=True)
        data = json.loads(re.search(r"window\.KAOT_I18N = (.*?);</script>", html).group(1))
        assert data["lang"] == "en"
        assert data["messages"]["js.request_failed"] == "Request failed: {error}"
        assert all(key.startswith(i18n.JS_KEY_PREFIX) for key in data["messages"])


class TestPagesInBothLanguages:
    """各页面双语渲染"""

    @pytest.mark.parametrize("url", all_page_urls())
    def test_page_renders_in_chinese(self, client, url) -> None:
        """测试页面中文渲染正常"""
        response = client.get(url)
        assert response.status_code == 200
        assert '<html lang="zh-CN">' in response.get_data(as_text=True)

    @pytest.mark.parametrize("url", all_page_urls())
    def test_page_has_no_chinese_in_english(self, en_client, url) -> None:
        """测试英文页面中没有遗留中文（语言切换按钮除外）"""
        response = en_client.get(url)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert '<html lang="en">' in html
        leftovers = chinese_fragments(html)
        assert not leftovers, f"{url} 英文页面存在中文: {leftovers}"

    def test_task_pages_in_english(self, flask_app, en_client) -> None:
        """测试任务列表与日志页英文（含各任务类型与状态）"""
        from app import runner

        task_ids = []
        for task_type, status in [("generate", "success"), ("execute", "failed"), ("install", "killed"),
                                  ("uninstall", "error"), ("basecfg", "success")]:
            task_id = f"i18n_test_{task_type}"
            runner.running_tasks[task_id] = {
                "task_id": task_id, "type": task_type, "status": status,
                "start_time": 1700000000.0, "end_time": 1700000005.0,
                "params": {"output_file": "x.yaml", "configfile": "app:/x.conf"}, "log_file": "",
            }
            task_ids.append(task_id)
        try:
            html = en_client.get("/tasks").get_data(as_text=True)
            for text in ["Generate Config", "Apply Tuning", "Install Library", "Uninstall Library",
                         "Generate Baseline", "Succeeded", "Failed", "Aborted", "Error"]:
                assert text in html
            assert not chinese_fragments(html)
            for task_id in task_ids:
                html = en_client.get(f"/logs/{task_id}").get_data(as_text=True)
                assert f"Task ID: {task_id}" in html
                assert not chinese_fragments(html), task_id
        finally:
            for task_id in task_ids:
                runner.running_tasks.pop(task_id, None)


class TestBackendMessages:
    """后端提示信息随语言变化"""

    @pytest.mark.parametrize("method,url,body,zh,en", [
        ("get", "/api/scenario/missing", None, "场景不存在", "Scenario not found"),
        ("get", "/api/feature/common/missing", None, "调优项不存在", "Tuning item not found"),
        ("get", "/api/library/missing", None, "加速库不存在", "Library not found"),
        ("get", "/api/task/missing", None, "任务不存在", "Task not found"),
        ("post", "/api/kill/missing", None, "任务不存在", "Task not found"),
        ("post", "/api/execute", {}, "缺少target_file参数", "Missing target_file parameter"),
        ("post", "/api/install", {}, "缺少library参数", "Missing library parameter"),
        ("get", "/api/config/missing_i18n.yaml", None, "文件不存在", "File not found"),
        ("get", "/api/not_exist", None, "请求的地址不存在", "The requested address does not exist"),
    ])
    def test_api_error_messages(self, flask_app, method, url, body, zh, en) -> None:
        """测试API错误信息按语言返回，中文与原有文案一致"""
        for locale, expected in (("zh", zh), ("en", en)):
            client = flask_app.test_client()
            client.set_cookie(i18n.LANG_COOKIE, locale)
            request = getattr(client, method)
            response = request(url, json=body) if body is not None else request(url)
            assert response.get_json()["error"] == expected

    def test_error_page_message(self, client, en_client) -> None:
        """测试错误页提示信息"""
        assert "场景不存在" in client.get("/scenario/missing").get_data(as_text=True)
        html = en_client.get("/scenario/missing").get_data(as_text=True)
        assert "Scenario not found" in html
        assert "Something went wrong" in html

    def test_unknown_page_message(self, client, en_client) -> None:
        """测试访问不存在的页面地址时，错误页提示信息随语言变化"""
        response = client.get("/not_exist")
        assert response.status_code == 404
        assert "请求的地址不存在" in response.get_data(as_text=True)
        response = en_client.get("/not_exist")
        assert response.status_code == 404
        assert "The requested address does not exist" in response.get_data(as_text=True)

    def test_api_data_follows_language(self, en_client) -> None:
        """测试API返回的配置数据随语言变化"""
        scenarios = {s["name"]: s for s in en_client.get("/api/scenarios").get_json()}
        assert scenarios["common"]["display_name"] == "General Purpose"

    def test_runner_messages_follow_request_language(self, flask_app) -> None:
        """测试KAOTRunner返回的提示信息使用当前请求的语言"""
        from app import runner

        with flask_app.test_request_context("/", headers={"Cookie": f"{i18n.LANG_COOKIE}=en"}):
            assert runner.kill_task("missing")["error"] == "Task not found"
            assert runner.delete_config_file("missing_i18n.yaml")["error"] == "File not found"
        with flask_app.test_request_context("/"):
            assert runner.kill_task("missing")["error"] == "任务不存在"


class TestJavaScriptTranslate:
    """前端 t() 函数测试（需要Node.js）"""

    NODE_SCRIPT = r"""
    global.document = { addEventListener() {} };
    global.window = { KAOT_I18N: {
        lang: 'en',
        messages: { 'js.hello': 'Hello {name}', 'js.plain': 'Plain', 'js.twice': '{a}-{a}' }
    } };
    const { t } = require(process.argv[1]);
    const results = {
        plain: t('js.plain'),
        params: t('js.hello', { name: 'KAOT' }),
        missingParam: t('js.hello'),
        repeated: t('js.twice', { a: 1 }),
        missingKey: t('js.missing'),
        inherited: t('toString'),
    };
    delete global.window.KAOT_I18N;
    results.noCatalog = t('js.plain');
    console.log(JSON.stringify(results));
    """

    def test_t_function(self) -> None:
        """测试t()的翻译、占位符替换及缺失回退"""
        node = shutil.which("node")
        if not node:
            pytest.skip("未安装Node.js")
        result = subprocess.run(
            [node, "-e", self.NODE_SCRIPT, str(APP_JS)],
            capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data == {
            "plain": "Plain",
            "params": "Hello KAOT",
            "missingParam": "Hello {name}",
            "repeated": "1-1",
            "missingKey": "js.missing",
            "inherited": "toString",
            "noCatalog": "js.plain",
        }


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
