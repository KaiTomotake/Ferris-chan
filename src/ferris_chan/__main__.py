import pathlib
import dotenv
import bot

DOTENV_PATH = pathlib.Path(__file__).parents[2].joinpath(".env")

bot.Client().run(dotenv.get_key(DOTENV_PATH, "DISCORD_TOKEN"))
