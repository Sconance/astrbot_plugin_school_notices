import importlib.util
import logging
import os
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def load_plugin():
    try:
        if os.environ.get('SCHOOL_TEST_STUBS') == '1':
            raise ImportError('CI adapter mocks')
        import astrbot.api
    except ImportError:
        for name in ['astrbot','astrbot.api','astrbot.api.event','astrbot.api.star']:
            mod = types.ModuleType(name);mod.__path__ = [];sys.modules[name] = mod
        api=sys.modules['astrbot.api'];api.AstrBotConfig=dict;api.logger=logging.getLogger('school-tests')
        event=sys.modules['astrbot.api.event']
        class Chain:
            def message(self, value): self.value=value;return self
        event.AstrMessageEvent=object;event.MessageChain=Chain
        event.filter=types.SimpleNamespace(EventMessageType=types.SimpleNamespace(ALL='all'),event_message_type=lambda *_:lambda f:f)
        star=sys.modules['astrbot.api.star']
        class Star:
            def __init__(self, context): self.context=context
        star.Star=Star;star.Context=object;star.StarTools=types.SimpleNamespace(get_data_dir=lambda _:ROOT/'unused')
        star.register=lambda *_:lambda cls:cls
    name='school_under_test'
    if name not in sys.modules:
        spec=importlib.util.spec_from_file_location(name,ROOT/'main.py',submodule_search_locations=[str(ROOT)])
        module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    return sys.modules[name]
