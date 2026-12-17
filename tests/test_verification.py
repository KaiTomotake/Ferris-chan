import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from ferris_chan.bot import (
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
def test_verification_button_has_restart_safe_custom_id(method: str) -> None:
    button = VerificationButton(method, 123456789012345678)
    assert button.item.custom_id == f"verify:{method}:123456789012345678"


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


@pytest.mark.asyncio
async def test_captcha_challenge_is_bound_to_its_initiator() -> None:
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

    assert await view.interaction_check(interaction) is False
    await modal.on_submit(interaction)

    assert response.send_message.await_count == 2
