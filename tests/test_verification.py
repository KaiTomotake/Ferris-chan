import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from ferris_chan.bot import (
    VERIFY_BUTTON_TEMPLATE,
    ImageCaptchaView,
    VerificationButton,
    VerificationCaptchaModal,
    can_assign_role,
    generate_captcha_image,
    generate_captcha_text,
)
from PIL import Image


def test_captcha_text_and_image_are_usable() -> None:
    text = generate_captcha_text()
    assert re.fullmatch(r"[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{5}", text)

    captcha_file = generate_captcha_image(text)
    captcha_file.fp.seek(0)
    with Image.open(captcha_file.fp) as image:
        assert image.format == "PNG"
        assert image.size == (220, 80)
    captcha_file.close()


@pytest.mark.parametrize("method", ["one_click", "math", "image"])
@pytest.mark.asyncio
async def test_verification_button_round_trips_custom_id(method: str) -> None:
    button = VerificationButton(method, 123456789012345678)
    custom_id = button.item.custom_id
    match = re.fullmatch(VERIFY_BUTTON_TEMPLATE, custom_id)
    assert match is not None

    restored = await VerificationButton.from_custom_id(None, button.item, match)
    assert restored.method == method
    assert restored.role_id == 123456789012345678


def test_role_assignment_requires_manage_roles_and_lower_target() -> None:
    guild = SimpleNamespace(id=1)
    bot_member = SimpleNamespace(
        guild_permissions=SimpleNamespace(manage_roles=True), top_role=object()
    )
    guild.me = bot_member
    role = MagicMock()
    role.guild.id = guild.id
    role.is_default.return_value = False
    role.managed = False
    role.__lt__.return_value = True

    assert can_assign_role(guild, role)

    bot_member.guild_permissions.manage_roles = False
    assert not can_assign_role(guild, role)
    bot_member.guild_permissions.manage_roles = True
    role.__lt__.return_value = False
    assert not can_assign_role(guild, role)
    role.__lt__.return_value = True
    role.managed = True
    assert not can_assign_role(guild, role)
    role.managed = False
    role.is_default.return_value = True
    assert not can_assign_role(guild, role)
    role.is_default.return_value = False
    guild.me = None
    assert not can_assign_role(guild, role)


@pytest.mark.asyncio
async def test_captcha_challenge_is_bound_to_its_initiator(monkeypatch) -> None:
    grant_role = AsyncMock()
    monkeypatch.setattr("ferris_chan.bot.grant_verification_role", grant_role)
    response = SimpleNamespace(send_message=AsyncMock())
    interaction = SimpleNamespace(user=SimpleNamespace(id=2), response=response)
    view = ImageCaptchaView(role_id=10, user_id=1, answer="ABCDE")
    modal = VerificationCaptchaModal(
        role_id=10,
        user_id=1,
        answer="ABCDE",
        title="画像認証",
        label="画像にある文字",
        reason="認証(画像認証)",
        max_length=10,
    )
    modal.answer_input = SimpleNamespace(value="ABCDE")

    assert await view.interaction_check(interaction) is False
    await modal.on_submit(interaction)

    assert response.send_message.await_count == 2
    grant_role.assert_not_awaited()
    assert modal.timeout == 600


@pytest.mark.parametrize(("answer", "should_grant"), [("wrong", False), ("abcde", True)])
@pytest.mark.asyncio
async def test_captcha_answer_controls_role_grant(
    monkeypatch, answer: str, should_grant: bool
) -> None:
    grant_role = AsyncMock()
    monkeypatch.setattr("ferris_chan.bot.grant_verification_role", grant_role)
    modal = VerificationCaptchaModal(
        role_id=10,
        user_id=1,
        answer="ABCDE",
        title="画像認証",
        label="画像にある文字",
        reason="認証(画像認証)",
        max_length=10,
    )
    modal.answer_input = SimpleNamespace(value=answer)
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=1), response=SimpleNamespace(send_message=AsyncMock())
    )

    await modal.on_submit(interaction)

    if should_grant:
        grant_role.assert_awaited_once_with(interaction, 10, "認証(画像認証)")
    else:
        grant_role.assert_not_awaited()
