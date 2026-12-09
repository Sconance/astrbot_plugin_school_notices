"""Group identity normalization and discovery, shared by settings and commands."""
import asyncio
import re
from astrbot.api import logger
from .rules import official_origins

class TargetsMixin:
    def resolve_target(self, value):
        """所有添加入口共用：群号/OpenID、旧标签和旧会话统一解析。"""
        value = str(value).strip()
        origin = self.group_choices.get(value, value)
        if len(origin.split(':', 2)) == 3:
            platform, kind, session = origin.split(':', 2)
            if not platform or kind not in ('GroupMessage', 'FriendMessage') or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', session):
                raise ValueError('接收目标会话格式不正确')
            return origin
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', origin):
            raise ValueError(f'接收群格式不正确：{value}')
        known = {v for v in self.group_choices.values()
                 if v.split(':', 2)[-1] == origin}
        if len(known) == 1:
            return next(iter(known))
        if len(known) > 1:
            raise ValueError(f'有多个机器人连接群 {origin}，请在目标群发送 学校通知 订阅')
        manager = getattr(self.context, 'platform_manager', None)
        platforms = getattr(manager, 'platform_insts', [])
        kind = 'aiocqhttp' if origin.isdigit() else 'qq_official'
        candidates = [p for p in platforms if p.meta().name == kind]
        if len(candidates) != 1:
            raise ValueError(f'无法确定群 {origin} 对应的机器人，请在目标群发送 学校通知 订阅')
        return f'{candidates[0].meta().id}:GroupMessage:{origin}'

    def normalized_targets(self, values):
        labels = {origin: label for label, origin in self.active_groups.items()}
        result = set()
        for value in values:
            if not str(value).strip():
                continue
            try:
                origin = self.resolve_target(value)
                result.add(labels.get(origin, origin))
            except ValueError:
                result.add(str(value).strip())  # 保留输入，供用户修正。
        return sorted(result)

    def target_details(self, rule):
        targets, errors = set(), []
        for value in rule.get('targets', []):
            if not value:
                continue
            try:
                targets.add(self.resolve_target(value))
            except ValueError as exc:
                errors.append(str(exc))
        try:
            targets.update(official_origins(rule))
        except ValueError as exc:
            errors.append(str(exc))
        return targets, errors

    def targets(self, rule):
        return self.target_details(rule)[0]

    def target_is(self, value, origin):
        try:
            return self.resolve_target(value) == origin
        except ValueError:
            return False

    async def refresh_groups(self):
        """从已连接的 OneBot 读取群名和群号，给原生设置页提供多选项。"""
        choices = dict(self.group_choices)
        connected = {p.meta().id for p in self.context.platform_manager.platform_insts if p.meta().name in ('aiocqhttp', 'qq_official')}
        active = {label: origin for label, origin in self.active_groups.items() if origin.split(':', 1)[0] in connected}
        for platform in self.context.platform_manager.platform_insts:
            if platform.meta().name != "aiocqhttp":
                continue
            try:
                groups = await asyncio.wait_for(platform.get_client().api.call_action("get_group_list"), 12)
                if isinstance(groups, dict):
                    groups = groups.get("data", [])
                # 请求成功才替换该平台列表；失败时保留上次成功结果。
                if not isinstance(groups, list):
                    raise ValueError('群列表响应格式不正确')
                fresh = {}
                for group in groups:
                    gid = str(group["group_id"])
                    origin = f"{platform.meta().id}:GroupMessage:{gid}"
                    label = f"{group.get('group_name', gid)}（{gid}） · {platform.meta().id}"
                    # 保留已保存的旧标签映射，群改名后也能继续推送。
                    choices[label] = origin
                    fresh[label] = origin
                active = {label: origin for label, origin in active.items() if origin.split(':', 1)[0] != platform.meta().id}
                active.update(fresh)
            except Exception as exc:
                logger.warning(f"[学校通知] 获取群列表失败，保留缓存：{exc}")
        self.group_choices = choices
        self.active_groups = active
        # 把旧群名标签换成当前标签，退群目标保留原始ID便于识别和取消。
        by_origin = {origin: label for label, origin in active.items()}
        changed = False
        for rule in self.config.get('subscriptions', []):
            try:
                targets = self.normalized_targets(rule.get('targets', []))
            except ValueError:
                # 无法唯一确定时保留输入，在状态中说明，不猜测发送对象。
                continue
            if targets != rule.get('targets', []):
                rule['targets'] = targets
                changed = True
        if changed:
            self.config.save_config()
        self.state["groups"] = choices
        self.state['active_groups'] = active
        self.save()
        schema = getattr(self.config, "schema", None)
        if schema:
            schema["subscriptions"]["templates"]["column"]["items"]["targets"]["options"] = sorted(active)

