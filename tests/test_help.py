"""도움말(cogs/help.py) 단위 테스트."""

import asyncio
from types import SimpleNamespace

import main as bot_main
from cogs import help as help_cog
from utils import ADMIN_USER_ID

ADMIN_COMMANDS = ("시간여행", "내용추가", "수정")


def _embed_all_text(embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    if embed.footer and embed.footer.text:
        parts.append(embed.footer.text)
    for field in embed.fields:
        parts.append(field.name or "")
        parts.append(field.value or "")
    return "\n".join(parts)


def test_default_help_disabled_and_aliases_registered():
    assert bot_main.bot.help_command is None
    cmd = help_cog.HelpCog.help_cmd
    assert cmd.name == "도움"
    assert "도움말" in cmd.aliases
    assert "help" in cmd.aliases


def test_non_admin_never_sees_admin_commands():
    categories = help_cog.get_visible_categories(is_admin=False)
    keys = [cat.key for cat in categories]
    assert "admin" not in keys

    overview = help_cog.build_help_embed("overview", is_admin=False)
    overview_text = _embed_all_text(overview)
    for admin_cmd in ADMIN_COMMANDS:
        assert admin_cmd not in overview_text

    # 일반 유저가 admin 키를 직접 요청해도 목차로 폴백해야 한다.
    fallback = help_cog.build_help_embed("admin", is_admin=False)
    fallback_text = _embed_all_text(fallback)
    assert fallback.title == "📖 손목걸고 도움말"
    for admin_cmd in ADMIN_COMMANDS:
        assert admin_cmd not in fallback_text


def test_admin_sees_all_commands_including_admin_only():
    categories = help_cog.get_visible_categories(is_admin=True)
    keys = [cat.key for cat in categories]
    assert "admin" in keys

    overview = help_cog.build_help_embed("overview", is_admin=True)
    overview_text = _embed_all_text(overview)
    assert "관리자" in (overview.title or "")
    for admin_cmd in ADMIN_COMMANDS:
        assert admin_cmd in overview_text

    admin_embed = help_cog.build_help_embed("admin", is_admin=True)
    admin_text = _embed_all_text(admin_embed)
    for admin_cmd in ADMIN_COMMANDS:
        assert admin_cmd in admin_text


def test_all_help_embeds_within_discord_limits():
    for is_admin in (False, True):
        keys = ["overview", *(cat.key for cat in help_cog.get_visible_categories(is_admin))]
        for key in keys:
            embed = help_cog.build_help_embed(key, is_admin=is_admin)
            assert len(embed.title or "") <= 256
            total = len(embed.title or "") + len(embed.description or "")
            for field in embed.fields:
                assert len(field.name or "") <= 256
                assert len(field.value or "") <= 1024
                total += len(field.name or "") + len(field.value or "")
            assert total <= 6000


def test_dictionary_source_notice_included():
    notice = help_cog.DICTIONARY_SOURCE_NOTICE
    assert "국립국어원 표준국어대사전 (2025년 5월 기준)" in notice

    for is_admin in (False, True):
        overview = help_cog.build_help_embed("overview", is_admin=is_admin)
        assert overview.footer.text is not None
        assert overview.footer.text.endswith(notice)

        study = help_cog.build_help_embed("study", is_admin=is_admin)
        assert notice in _embed_all_text(study)


def test_launcher_sends_ephemeral_per_clicker_role_and_deletes_on_author():
    class FakeResponse:
        def __init__(self):
            self.calls = []
            self.edits = []

        async def send_message(self, **kwargs):
            self.calls.append(kwargs)

        async def edit_message(self, **kwargs):
            self.edits.append(kwargs)

    class FakeMessage:
        def __init__(self):
            self.deleted = False

        async def delete(self):
            self.deleted = True

    async def scenario():
        launcher_msg = FakeMessage()
        view = help_cog.HelpLauncherView(author_id=ADMIN_USER_ID)
        view.message = launcher_msg

        # 1) 일반 유저가 클릭하면 일반 Ephemeral만 전송되고, 관리자용 런처 메시지는 유지
        normal_resp = FakeResponse()
        normal_interaction = SimpleNamespace(
            user=SimpleNamespace(id=123456),
            response=normal_resp,
            message=launcher_msg,
        )
        await view.open_help.callback(normal_interaction)
        assert len(normal_resp.calls) == 1
        assert normal_resp.calls[0]["ephemeral"] is True
        normal_text = _embed_all_text(normal_resp.calls[0]["embed"])
        for admin_cmd in ADMIN_COMMANDS:
            assert admin_cmd not in normal_text
        assert launcher_msg.deleted is False

        # 2) 호출자 본인(관리자)이 클릭하면 관리자 Ephemeral이 전송되고 런처 메시지 즉시 삭제
        admin_resp = FakeResponse()
        admin_interaction = SimpleNamespace(
            user=SimpleNamespace(id=ADMIN_USER_ID),
            response=admin_resp,
            message=launcher_msg,
        )
        await view.open_help.callback(admin_interaction)
        assert len(admin_resp.calls) == 1
        assert admin_resp.calls[0]["ephemeral"] is True
        admin_text = _embed_all_text(admin_resp.calls[0]["embed"])
        for admin_cmd in ADMIN_COMMANDS:
            assert admin_cmd in admin_text
        assert launcher_msg.deleted is True
        assert view.is_finished() is True

        # 3) 드롭다운 카테고리 전환 검증 (관리자 → admin 선택)
        admin_help_view = admin_resp.calls[0]["view"]
        select = admin_help_view.children[0]
        select._values = ["admin"]
        switch_resp = FakeResponse()
        switch_interaction = SimpleNamespace(
            user=SimpleNamespace(id=ADMIN_USER_ID),
            response=switch_resp,
        )
        await select.callback(switch_interaction)
        assert len(switch_resp.edits) == 1
        switched_text = _embed_all_text(switch_resp.edits[0]["embed"])
        for admin_cmd in ADMIN_COMMANDS:
            assert admin_cmd in switched_text

        # 4) 일반 유저가 admin 값을 넘겨도 관리자 명령어가 노출되지 않고 목차로 폴백
        non_admin_switch_resp = FakeResponse()
        non_admin_switch = SimpleNamespace(
            user=SimpleNamespace(id=999999),
            response=non_admin_switch_resp,
        )
        await select.callback(non_admin_switch)
        assert len(non_admin_switch_resp.edits) == 1
        safe_text = _embed_all_text(non_admin_switch_resp.edits[0]["embed"])
        for admin_cmd in ADMIN_COMMANDS:
            assert admin_cmd not in safe_text

    asyncio.run(scenario())
