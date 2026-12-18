import asyncio
import collections
import contextlib
import datetime
import io
import json
import logging
import pathlib
import random
import secrets
import sqlite3
import typing
import unicodedata

import discord
import discord.ext.tasks
from PIL import Image, ImageDraw, ImageFont

JST = datetime.timezone(datetime.timedelta(hours=9))
DB_PATH = pathlib.Path(__file__).parents[2].joinpath("bot.db")
JSON_PATH = pathlib.Path(__file__).parents[2].joinpath("questions.json")

log = logging.getLogger(__name__)

RANK_EMOJIS = {1: "🥇", 2: "🥈", 3: "🥉"}
CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
VERIFY_BUTTON_TEMPLATE = r"verify:(?P<method>one_click|math|image):(?P<role_id>[1-9][0-9]{0,19})"

ranking_locks: collections.defaultdict[int, asyncio.Lock] = collections.defaultdict(asyncio.Lock)

def today_jst() -> str:
    return datetime.datetime.now(JST).date().isoformat()

def init_db() -> None:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS channels (
                guild_id   INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS counter (
                id    INTEGER PRIMARY KEY CHECK (id = 1),
                value INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                post_id     INTEGER PRIMARY KEY AUTOINCREMENT,
                question_id TEXT NOT NULL,
                posted_date TEXT NOT NULL,
                ranking_message_id INTEGER
            )
            """
        )
        columns = [row[1] for row in conn.execute("PRAGMA table_info(posts)")]
        if "ranking_message_id" not in columns:
            conn.execute("ALTER TABLE posts ADD COLUMN ranking_message_id INTEGER")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS solvers (
                post_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                rank    INTEGER NOT NULL,
                PRIMARY KEY (post_id, user_id)
            )
            """
        )

def save_channel(guild_id: int, channel_id: int) -> None:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            """
            INSERT INTO channels (guild_id, channel_id) VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id
            """,
            (guild_id, channel_id),
        )

def load_channels() -> list[int]:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
        return [row[0] for row in conn.execute("SELECT channel_id FROM channels")]

def save_counter(value: int) -> None:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            """
            INSERT INTO counter (id, value) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET value = excluded.value
            """,
            (value,),
        )

def load_counter() -> int | None:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
        row = conn.execute("SELECT value FROM counter WHERE id = 1").fetchone()
        return row[0] if row else None

def create_post(question_id: str) -> int:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn, conn:
        cur = conn.execute(
            "INSERT INTO posts (question_id, posted_date) VALUES (?, ?)",
            (question_id, today_jst()),
        )
        return cur.lastrowid

def load_post(post_id: int) -> tuple[str, str] | None:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
        return conn.execute(
            "SELECT question_id, posted_date FROM posts WHERE post_id = ?",
            (post_id,),
        ).fetchone()

def load_ranking_message_id(post_id: int) -> int | None:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
        row = conn.execute(
            "SELECT ranking_message_id FROM posts WHERE post_id = ?", (post_id,)
        ).fetchone()
        return row[0] if row else None

def save_ranking_message_id(post_id: int, message_id: int) -> None:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "UPDATE posts SET ranking_message_id = ? WHERE post_id = ?",
            (message_id, post_id),
        )

def add_solver(post_id: int, user_id: int) -> int | None:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn, conn:
        if conn.execute(
            "SELECT 1 FROM solvers WHERE post_id = ? AND user_id = ?",
            (post_id, user_id),
        ).fetchone():
            return None
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM solvers WHERE post_id = ?", (post_id,)
        ).fetchone()
        rank = count + 1
        conn.execute(
            "INSERT INTO solvers (post_id, user_id, rank) VALUES (?, ?, ?)",
            (post_id, user_id, rank),
        )
        return rank

def load_top_solvers(post_id: int, limit: int = 3) -> list[tuple[int, int]]:
    with contextlib.closing(sqlite3.connect(DB_PATH)) as conn:
        return conn.execute(
            "SELECT rank, user_id FROM solvers WHERE post_id = ? ORDER BY rank LIMIT ?",
            (post_id, limit),
        ).fetchall()

def load_questions() -> dict[str, dict[str, typing.Any]]:
    with JSON_PATH.open(encoding="utf-8") as f:
        return json.load(f)

def next_question_id(questions: dict[str, typing.Any], current: int | None) -> str:
    ids = sorted(int(k) for k in questions)
    if current is not None:
        for i in ids:
            if i > current:
                return str(i)
    return str(ids[0])

def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()

def is_active(posted_date: str) -> bool:
    return posted_date == today_jst()

def build_question_content(question_id: str, question: dict[str, typing.Any]) -> str:
    return (
        f"**問題 #{question_id}**（難易度: {question['difficulty']})\n"
        f"このプログラムの出力を答えよ。"
        f"```rs\n{question['code']}\n```"
    )

def build_view(post_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(AnswerButton(post_id))
    return view

def can_assign_role(guild: discord.Guild, role: discord.Role) -> bool:
    bot_member = guild.me
    return (
        role.guild.id == guild.id
        and not role.is_default()
        and not role.managed
        and bot_member is not None
        and bot_member.guild_permissions.manage_roles
        and role < bot_member.top_role
    )

def generate_captcha_text(length: int = 5) -> str:
    return "".join(secrets.choice(CAPTCHA_ALPHABET) for _ in range(length))

def generate_captcha_choices(answer: str) -> list[str]:
    choices = {answer}
    while len(choices) < 5:
        choices.add(generate_captcha_text(len(answer)))
    result = list(choices)
    secrets.SystemRandom().shuffle(result)
    return result

def generate_captcha_image(text: str) -> discord.File:
    width, height = 220, 80
    image = Image.new("RGB", (width, height), color=(245, 245, 245))
    draw = ImageDraw.Draw(image)
    for _ in range(400):
        x, y = secrets.randbelow(width), secrets.randbelow(height)
        shade = secrets.randbelow(121) + 100
        draw.point((x, y), fill=(shade, shade, shade))
    for _ in range(6):
        points = [
            (secrets.randbelow(width), secrets.randbelow(height))
            for _ in range(2)
        ]
        shade = secrets.randbelow(51) + 150
        draw.line(points, fill=(shade, shade, shade), width=1)

    try:
        font = ImageFont.load_default(size=36)
    except TypeError:
        font = ImageFont.load_default()
    bounds = draw.textbbox((0, 0), text, font=font)
    x = (width - (bounds[2] - bounds[0])) // 2
    y = (height - (bounds[3] - bounds[1])) // 2
    draw.text((x, y), text, fill=(20, 20, 20), font=font)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return discord.File(buffer, filename="captcha.png")

async def grant_verification_role(
    interaction: discord.Interaction, role_id: int, reason: str
) -> None:
    guild = interaction.guild
    if guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "サーバー内でのみ認証できます。", ephemeral=True
        )
        return

    role = guild.get_role(role_id)
    if role is None or not can_assign_role(guild, role):
        await interaction.response.send_message(
            "ロールが見つからないか、BOTが付与できません。", ephemeral=True
        )
        return
    if role in interaction.user.roles:
        await interaction.response.send_message("既に認証済みです。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await interaction.user.add_roles(role, reason=reason)
    except discord.Forbidden:
        await interaction.followup.send(
            "権限不足でロールを付与できません。", ephemeral=True
        )
        return
    except discord.HTTPException:
        log.exception("認証ロールの付与に失敗しました")
        await interaction.followup.send(
            "通信エラーでロールを付与できませんでした。時間を置いて再度お試しください。",
            ephemeral=True,
        )
        return
    await interaction.followup.send("認証に成功しました。", ephemeral=True)

class VerificationCaptchaModal(discord.ui.Modal):
    def __init__(
        self,
        role_id: int,
        user_id: int,
        answer: str,
        title: str,
        label: str,
        reason: str,
        max_length: int,
    ) -> None:
        super().__init__(title=title, timeout=600)
        self.role_id = role_id
        self.user_id = user_id
        self.answer = answer
        self.reason = reason
        self.answer_input = discord.ui.TextInput(
            label=label, min_length=1, max_length=max_length
        )
        self.add_item(self.answer_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "この認証は開始したユーザーのみ回答できます。", ephemeral=True
            )
            return
        if self.answer_input.value.strip().upper() != self.answer.upper():
            await interaction.response.send_message(
                "不正解です。もう一度お試しください。", ephemeral=True
            )
            return
        await grant_verification_role(interaction, self.role_id, self.reason)

class ImageCaptchaSelect(discord.ui.Select):
    def __init__(self, answer: str, role_id: int, choices: list[str]) -> None:
        super().__init__(
            placeholder="正しいものを選択",
            options=[
                discord.SelectOption(label=choice, value=choice) for choice in choices
            ],
            min_values=1,
            max_values=1,
        )
        self.answer = answer
        self.role_id = role_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.values[0] != self.answer:
            await interaction.response.send_message(
                "不正解です。もう一度お試しください。", ephemeral=True
            )
            return
        await grant_verification_role(interaction, self.role_id, "認証(画像認証)")

class ImageCaptchaView(discord.ui.View):
    def __init__(self, role_id: int, user_id: int, answer: str) -> None:
        super().__init__(timeout=120)
        self.user_id = user_id
        self.add_item(
            ImageCaptchaSelect(answer, role_id, generate_captcha_choices(answer))
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(
            "この認証は開始したユーザーのみ回答できます。", ephemeral=True
        )
        return False

class VerificationButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=VERIFY_BUTTON_TEMPLATE,
):
    def __init__(self, method: str, role_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="認証",
                style=discord.ButtonStyle.primary,
                custom_id=f"verify:{method}:{role_id}",
            )
        )
        self.method = method
        self.role_id = role_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[typing.Any],
        match: typing.Match[str],
        /,
    ) -> "VerificationButton":
        return cls(match["method"], int(match["role_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.method == "one_click":
            await grant_verification_role(
                interaction, self.role_id, "認証(ワンクリック)"
            )
            return
        if self.method == "math":
            left = secrets.randbelow(10) + 1
            right = secrets.randbelow(10) + 1
            await interaction.response.send_modal(
                VerificationCaptchaModal(
                    self.role_id,
                    interaction.user.id,
                    str(left + right),
                    "計算式認証",
                    f"{left} + {right} =",
                    "認証(計算式)",
                    2,
                )
            )
            return

        answer = generate_captcha_text()
        embed = discord.Embed(
            title="画像認証",
            description="画像にある文字を選択してください。",
            color=discord.Colour.blurple(),
        )
        embed.set_image(url="attachment://captcha.png")
        await interaction.response.send_message(
            embed=embed,
            file=generate_captcha_image(answer),
            view=ImageCaptchaView(self.role_id, interaction.user.id, answer),
            ephemeral=True,
        )

class AnswerModal(discord.ui.Modal, title="回答"):
    answer = discord.ui.TextInput(label="答え", max_length=200)

    def __init__(self, post_id: int, question_id: str) -> None:
        super().__init__()
        self.post_id = post_id
        self.question_id = question_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        post = load_post(self.post_id)
        if post is None or not is_active(post[1]):
            await interaction.response.send_message(
                "この問題の回答受付は終了しました。", ephemeral=True
            )
            return

        question = load_questions().get(self.question_id)
        if question is None:
            await interaction.response.send_message(
                "問題データが見つかりませんでした。", ephemeral=True
            )
            return

        if normalize(self.answer.value) != normalize(str(question["answer"])):
            await interaction.response.send_message(
                f"❌ 不正解です。\n**ヒント:** {question['hint']}", ephemeral=True
            )
            return

        rank = add_solver(self.post_id, interaction.user.id)
        if rank is None:
            await interaction.response.send_message(
                "✅ 正解です！（既に正解済みです）", ephemeral=True
            )
            return

        await interaction.response.send_message("✅ 正解です！", ephemeral=True)

        if rank <= 3 and interaction.channel is not None:
            await update_ranking(interaction.channel, self.post_id, self.question_id)

async def update_ranking(
    channel: discord.abc.Messageable, post_id: int, question_id: str
) -> None:
    async with ranking_locks[post_id]:
        lines = [
            f"{RANK_EMOJIS[r]} {r}位: <@{user_id}>"
            for r, user_id in load_top_solvers(post_id)
        ]
        embed = discord.Embed(
            title=f"問題 #{question_id} 正解者ランキング",
            description="\n".join(lines),
        )
        message_id = load_ranking_message_id(post_id)
        if message_id is not None:
            try:
                await channel.get_partial_message(message_id).edit(embed=embed)
                return
            except discord.NotFound:
                pass
        message = await channel.send(embed=embed)
        save_ranking_message_id(post_id, message.id)

class AnswerButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"quiz:answer:(?P<post_id>[0-9]+)",
):
    def __init__(self, post_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="回答する",
                style=discord.ButtonStyle.primary,
                custom_id=f"quiz:answer:{post_id}",
            )
        )
        self.post_id = post_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[typing.Any],
        match: typing.Match[str],
        /,
    ) -> "AnswerButton":
        return cls(int(match["post_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        post = load_post(self.post_id)
        if post is None or not is_active(post[1]):
            await interaction.response.defer()
            return
        await interaction.response.send_modal(AnswerModal(self.post_id, post[0]))

class Client(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self.tree = discord.app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        init_db()
        self.add_dynamic_items(AnswerButton, VerificationButton)
        self.tree.add_command(set_question_channel)
        self.tree.add_command(random_question)
        self.tree.add_command(verify)
        self.tree.add_command(credit)
        await self.tree.sync()
        self.daily_question.start()

    @discord.ext.tasks.loop(time=datetime.time(hour=5, minute=0, tzinfo=JST))
    async def daily_question(self) -> None:
        channel = self.get_channel(1533504892503855166)
        await channel.send("start daily_question...")
        try:
            questions = load_questions()
            question_id = next_question_id(questions, load_counter())
            save_counter(int(question_id))
        except Exception:
            log.exception("問題の読み込みに失敗しました")
            return

        content = build_question_content(question_id, questions[question_id])
        for channel_id in load_channels():
            try:
                channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
                post_id = create_post(question_id)
                await channel.send(content, view=build_view(post_id))
            except Exception:
                log.exception("チャンネル %s への出題に失敗しました", channel_id)

    @daily_question.before_loop
    async def before_daily_question(self) -> None:
        await self.wait_until_ready()

@discord.app_commands.command(name="set", description="問題を送信するチャンネルを設定します")
@discord.app_commands.guild_only
@discord.app_commands.default_permissions(administrator=True)
@discord.app_commands.describe(channel="問題を送信するチャンネル")
async def set_question_channel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    save_channel(channel.guild.id, channel.id)
    embed = discord.Embed(title="問題を送信するチャンネルを設定しました")
    embed.add_field(name="チャンネル", value=channel.mention, inline=False)
    await interaction.response.send_message(embed=embed)

@discord.app_commands.command(name="question", description="指定した難易度の問題をランダムに出題します")
@discord.app_commands.guild_only
@discord.app_commands.describe(difficulty="問題の難易度")
async def random_question(interaction: discord.Interaction, difficulty: int) -> None:
    questions = load_questions()
    candidates = [qid for qid, q in questions.items() if q["difficulty"] == difficulty]
    if not candidates:
        await interaction.response.send_message(
            f"難易度 {difficulty} の問題はありません。", ephemeral=True
        )
        return

    question_id = random.choice(candidates)
    post_id = create_post(question_id)
    await interaction.response.send_message(
        build_question_content(question_id, questions[question_id]),
        view=build_view(post_id),
    )

@discord.app_commands.command(name="verify", description="認証パネルを設置します")
@discord.app_commands.guild_only
@discord.app_commands.default_permissions(administrator=True)
@discord.app_commands.choices(verify_type=[
    discord.app_commands.Choice(name="ワンクリック", value="one_click"),
    discord.app_commands.Choice(name="計算式", value="math"),
    discord.app_commands.Choice(name="画像認証", value="image"),
])
@discord.app_commands.describe(
    role="認証後に付与するロール",
    verify_type="認証方法",
    title="パネルのタイトル",
    description="パネルの説明文",
    image="パネルの画像",
)
async def verify(
    interaction: discord.Interaction,
    role: discord.Role,
    verify_type: discord.app_commands.Choice[str],
    title: str = "認証パネル",
    description: str = "以下のボタンから認証を行ってください。",
    image: discord.Attachment | None = None,
) -> None:
    guild = interaction.guild
    if guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "サーバー内でのみ利用できます。", ephemeral=True
        )
        return
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "この機能は管理者のみ利用できます。", ephemeral=True
        )
        return
    if not can_assign_role(guild, role):
        await interaction.response.send_message(
            "このロールを付与するには、BOTのManage Roles権限と、対象ロールより上のBOTロールが必要です。",
            ephemeral=True,
        )
        return
    if not title.strip() or len(title) > 256 or len(description) > 4096:
        await interaction.response.send_message(
            "タイトルは1〜256文字、説明文は4096文字以内で指定してください。",
            ephemeral=True,
        )
        return
    if image is not None and not (image.content_type or "").startswith("image/"):
        await interaction.response.send_message(
            "画像ファイルを指定してください。", ephemeral=True
        )
        return
    channel = interaction.channel
    if not isinstance(channel, discord.abc.Messageable):
        await interaction.response.send_message(
            "このチャンネルにはパネルを設置できません。", ephemeral=True
        )
        return

    panel_embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Colour.blurple(),
    )
    if image is not None:
        panel_embed.set_image(url=image.url)
    view = discord.ui.View(timeout=None)
    view.add_item(VerificationButton(verify_type.value, role.id))

    await interaction.response.defer(ephemeral=True)
    try:
        await channel.send(embed=panel_embed, view=view)
    except discord.Forbidden:
        await interaction.followup.send(
            "このチャンネルにパネルを送信する権限がありません。", ephemeral=True
        )
        return
    except discord.HTTPException:
        log.exception("認証パネルの送信に失敗しました")
        await interaction.followup.send(
            "通信エラーでパネルを設置できませんでした。時間を置いて再度お試しください。",
            ephemeral=True,
        )
        return
    await interaction.followup.send(
        f"認証パネルを設置しました。種類: {verify_type.name} / ロール: {role.mention}",
        ephemeral=True,
    )

@discord.app_commands.command(name="credit", description="クレジットを表示します")
async def credit(interaction: discord.Interaction) -> None:
    await interaction.response.send_message("本BOTは、David Tolnay氏の [dtolnay/rust-quiz](https://github.com/dtolnay/rust-quiz) を利用しており、そのコンテンツは [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) に基づいて提供されています。")
