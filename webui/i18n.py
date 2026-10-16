#!/usr/bin/env python3
"""
KAOT WebUI - 国际化(i18n)支持
负责加载语言包、确定当前请求的语言、翻译界面文案
"""

import os
import re
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import yaml
from flask import g, has_request_context, request

LOCALES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'locales')

DEFAULT_LOCALE = 'zh'
# 语言代码 -> html lang属性、语言切换按钮上显示的名称
LANGUAGES = {
    'zh': {'html_lang': 'zh-CN', 'label': '中文'},
    'en': {'html_lang': 'en', 'label': 'EN'},
}

LANG_COOKIE = 'kaot_lang'
LANG_COOKIE_MAX_AGE = 365 * 24 * 3600

# 以此前缀开头的词条会下发给浏览器，供JS中的t()使用
JS_KEY_PREFIX = 'js.'

_PLACEHOLDER = re.compile(r'\{(\w+)\}')


def _flatten(data: Dict, prefix: str = '') -> Dict[str, str]:
    items = {}
    for key, value in data.items():
        full_key = f'{prefix}{key}'
        if isinstance(value, dict):
            items.update(_flatten(value, full_key + '.'))
        else:
            items[full_key] = str(value)
    return items


def load_catalog(locale: str) -> Dict[str, str]:
    """读取语言包，展开为 'section.key' 形式的扁平字典"""
    path = os.path.join(LOCALES_DIR, f'{locale}.yaml')
    with open(path, 'r', encoding='utf-8') as f:
        return _flatten(yaml.safe_load(f) or {})


def _load_catalogs() -> Dict[str, Dict[str, str]]:
    default = load_catalog(DEFAULT_LOCALE)
    catalogs = {}
    for locale in LANGUAGES:
        if locale == DEFAULT_LOCALE:
            catalogs[locale] = default
        else:
            # 缺失的词条回退到默认语言
            catalogs[locale] = {**default, **load_catalog(locale)}
    return catalogs


CATALOGS = _load_catalogs()
JS_CATALOGS = {
    locale: {k: v for k, v in catalog.items() if k.startswith(JS_KEY_PREFIX)}
    for locale, catalog in CATALOGS.items()
}


def normalize_locale(value: Optional[str]) -> Optional[str]:
    """将 zh-CN、en_US 等写法归一为支持的语言代码，不支持时返回None"""
    if not value:
        return None
    primary = value.replace('_', '-').split('-')[0].lower()
    return primary if primary in LANGUAGES else None


def get_locale() -> str:
    """当前请求的语言：Cookie中保存的选择，否则为默认语言；请求上下文之外（如后台线程）使用默认语言"""
    if not has_request_context():
        return DEFAULT_LOCALE
    if 'locale' not in g:
        g.locale = normalize_locale(request.cookies.get(LANG_COOKIE)) or DEFAULT_LOCALE
    return g.locale


def translate(locale: str, key: str, **params: Any) -> str:
    """按指定语言翻译，支持 {name} 形式的占位符；词条不存在时返回key本身"""
    text = CATALOGS.get(locale, CATALOGS[DEFAULT_LOCALE]).get(key, key)
    if params:
        text = _PLACEHOLDER.sub(
            lambda m: str(params[m.group(1)]) if m.group(1) in params else m.group(0), text)
    return text


def gettext(key: str, **params: Any) -> str:
    """按当前请求的语言翻译"""
    return translate(get_locale(), key, **params)


def localize(data: Dict, field: str, locale: Optional[str] = None, default: Any = '') -> Any:
    """读取配置项字段的指定语言版本（如 title_en），缺失时回退到原字段"""
    locale = locale or get_locale()
    if locale != DEFAULT_LOCALE:
        value = data.get(f'{field}_{locale}')
        if value:
            return value
    return data.get(field, default)


def safe_redirect_target(target: Optional[str]) -> Optional[str]:
    """仅允许站内相对路径，防止切换语言的跳转被利用做开放重定向"""
    if not target or any(c in target for c in '\\\t\r\n'):
        return None
    if not target.startswith('/') or target.startswith('//'):
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return None
    return target


def _template_context() -> Dict[str, Any]:
    locale = get_locale()
    html_lang = LANGUAGES[locale]['html_lang']
    return {
        'current_locale': locale,
        'html_lang': html_lang,
        'languages': LANGUAGES,
        'js_i18n': {'lang': html_lang, 'messages': JS_CATALOGS[locale]},
    }


def init_app(app) -> None:
    """在Flask应用中注册模板翻译函数 _() 及语言相关的模板变量"""
    app.jinja_env.globals['_'] = gettext
    app.context_processor(_template_context)
