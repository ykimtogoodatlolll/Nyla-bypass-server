import os
import io
import json
import time
import asyncio
import aiohttp
import subprocess
import unicodedata
from datetime import datetime, timezone
from collections import defaultdict
import discord
from discord import app_commands
from discord.ext import commands

ALLOWED_GUILD_ID = 1534270092932808906
CHANNEL_ID = 1534271905538773132
DEFAULT_INTRO_FILE = "madebynyla.mp3"
PRESET_INTRO_FILE = "intro1.mp3"
PRESET_OUTRO_FILE = "outro1.mp3"
UNLIMITED_ROLE_NAME = "UNLIMITED"
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
DATA_FILE = "bot_data.json"
DAILY_LIMIT = 5

user_uses = defaultdict(list)
bonus_uses = defaultdict(int)

def load_stats():
    if not os.path.exists(DATA_FILE):
        return
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k, v in data.get("user_uses", {}).items():
            user_uses[int(k)] = [float(ts) for ts in v]
        for k, v in data.get("bonus_uses", {}).items():
            bonus_uses[int(k)] = int(v)
    except Exception as e:
        print(f"Failed to load stats: {e}")

def save_stats():
    payload = {
        "user_uses": {str(k): v for k, v in user_uses.items() if v},
        "bonus_uses": {str(k): v for k, v in bonus_uses.items() if v > 0},
    }
    tmp_file = f"{DATA_FILE}.tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_file, DATA_FILE)
    except Exception as e:
        print(f"Failed to save stats: {e}")

def get_remaining_uses(user_id: int) -> tuple[int, int]:
    now_ts = datetime.now(timezone.utc).timestamp()
    cutoff = now_ts - 86400
    old_len = len(user_uses[user_id])
    user_uses[user_id] = [ts for ts in user_uses[user_id] if ts > cutoff]
    if len(user_uses[user_id]) != old_len:
        save_stats()
    base_remaining = max(0, DAILY_LIMIT - len(user_uses[user_id]))
    extra = bonus_uses[user_id]
    next_reset = int(min(user_uses[user_id]) + 86400) if user_uses[user_id] else 0
    return base_remaining + extra, next_reset

def has_unlimited_role(member: discord.Member) -> bool:
    target = unicodedata.normalize("NFKC", UNLIMITED_ROLE_NAME).upper()
    for role in member.roles:
        if unicodedata.normalize("NFKC", role.name).upper() == target:
            return True
    return False
class SaveFileView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Save File", style=discord.ButtonStyle.green, custom_id="save_file_btn")
    async def save_file(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        msg = interaction.message
        if not msg or not msg.attachments:
            await interaction.followup.send("Could not find the attached file on this message.", ephemeral=True)
            return
        attachment = msg.attachments[0]
        file_bytes = await attachment.read()
        await interaction.followup.send(
            content=f"**Ready!** Tap below to download `{attachment.filename}` directly to your device:",
            file=discord.File(io.BytesIO(file_bytes), filename=attachment.filename),
            ephemeral=True,
        )

def render_stitched_audio_fast(
    input_path: str,
    output_path: str,
    intro_paths: list[str] | None = None,
    outro_paths: list[str] | None = None,
    pitch: float = 1.0,
    volume_db: float = 0.0,
    distortion: float = 0.0,
):
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    inputs = []
    if intro_paths:
        for p in intro_paths:
            if p and os.path.exists(p):
                inputs.append(p)
    inputs.append(input_path)
    if outro_paths:
        for p in outro_paths:
            if p and os.path.exists(p):
                inputs.append(p)

    for inp in inputs:
        cmd.extend(["-i", inp])

    n = len(inputs)
    prep = "".join(f"[{i}:a]aresample=32000,aformat=channel_layouts=stereo[a{i}];" for i in range(n))
    concat_in = "".join(f"[a{i}]" for i in range(n))
    concat_part = f"{concat_in}concat=n={n}:v=0:a=1[joined];"

    filters = []
    safe_pitch = max(0.5, min(2.0, pitch))
    if abs(safe_pitch - 1.0) > 0.001:
        filters.append(f"asetrate=32000*{safe_pitch},aresample=32000")
    if abs(volume_db) > 0.01:
        filters.append(f"volume={volume_db}dB")
    if distortion > 0:
        gain = min(20.0, distortion * 5.0)
        filters.append(f"volume={gain}dB,alimiter=limit=0.85")

    if filters:
        effect_chain = f"[joined]{','.join(filters)}[final]"
    else:
        effect_chain = "[joined]acopy[final]"

    filter_complex = prep + concat_part + effect_chain
    cmd.extend(["-filter_complex", filter_complex, "-map", "[final]", "-c:a", "libmp3lame", "-q:a", "2", output_path])
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "FFmpeg processing failed.")

async def query_shazam_apify(audio_bytes: bytes, filename: str) -> dict:
    try:
        from shazamio import Shazam
        shazam = Shazam()
        out = await shazam.recognize(audio_bytes)
        track = out.get("track")
        if track:
            return {
                "matched": True,
                "title": track.get("title", "Unknown Title"),
                "artist": track.get("subtitle", "Unknown Artist"),
            }
        return {"matched": False}
    except ImportError:
        pass
    except Exception as e:
        return {"error": str(e)}

    if not APIFY_TOKEN:
        return {"error": "Neither shazamio nor APIFY_TOKEN is configured."}

    url = f"https://apify.com{APIFY_TOKEN}"
    async with aiohttp.ClientSession() as session:
        form = aiohttp.FormData()
        form.add_field("file", audio_bytes, filename=filename)
        async with session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=60)) as resp:
            if resp.status not in (200, 201):
                return {"error": f"Shazam API returned status {resp.status}"}
            data = await resp.json()
            if isinstance(data, list) and data:
                item = data[0]
                if item.get("title"):
                    return {
                        "matched": True,
                        "title": item.get("title", "Unknown Title"),
                        "artist": item.get("subtitle") or item.get("artist", "Unknown Artist"),
                    }
            return {"matched": False}
class MyBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        self.add_view(SaveFileView())
        try:
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} global commands.")
        except Exception as e:
            print(f"Global sync error: {e}")

bot = MyBot()

def is_correct_channel():
    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.guild_id != ALLOWED_GUILD_ID:
            await interaction.response.send_message("Access Denied: Wrong server.", ephemeral=True)
            return False
        if interaction.channel_id != CHANNEL_ID:
            await interaction.response.send_message(
                f"Access Denied: Commands can only be invoked in <#{CHANNEL_ID}>.", ephemeral=True
            )
            return False
        return True
    return app_commands.check(predicate)

@bot.event
async def on_ready():
    load_stats()
    print(f"Bot is up and operational as: {bot.user} (ID: {bot.user.id})")
    print(f"Connected guilds: {[(g.name, g.id) for g in bot.guilds]}")
    for guild in bot.guilds:
        if guild.id != ALLOWED_GUILD_ID:
            await guild.leave()
    try:
        guild_obj = discord.Object(id=ALLOWED_GUILD_ID)
        bot.tree.copy_global_to(guild=guild_obj)
        guild_synced = await bot.tree.sync(guild=guild_obj)
        print(f"Synced {len(guild_synced)} guild commands to {ALLOWED_GUILD_ID}.")
        bot.tree.clear_commands(guild=None)
        await bot.tree.sync()
        print("Cleared duplicate global commands.")
    except Exception as e:
        print(f"Guild sync note (global commands remain active): {e}")

@bot.tree.command(name="bypass", description="Process audio/video into MP3 with intro1.mp3, outro1.mp3, custom files, and effects")
@is_correct_channel()
@app_commands.choices(
    intro_preset=[
        app_commands.Choice(name="intro1.mp3", value="intro1.mp3"),
    ],
    outro_preset=[
        app_commands.Choice(name="outro1.mp3", value="outro1.mp3"),
    ],
)
@app_commands.describe(
    file="Audio or video file to process",
    intro_preset="Built-in intro option (intro1.mp3)",
    outro_preset="Built-in outro option (outro1.mp3)",
    custom_intro="Optional custom intro audio/video file (UNLIMITED role required)",
    custom_outro="Optional custom outro audio/video file",
    pitch="Pitch multiplier (e.g. 1.0, 1.1, 1.2)",
    volume_db="Volume boost/cut in dB (e.g. 0.0, 3.0, -5.0)",
    distortion="Distortion amount (0.0 to 4.0)",
)
async def bypass_cmd(
    interaction: discord.Interaction,
    file: discord.Attachment,
    intro_preset: app_commands.Choice[str] | None = None,
    outro_preset: app_commands.Choice[str] | None = None,
    custom_intro: discord.Attachment | None = None,
    custom_outro: discord.Attachment | None = None,
    pitch: float = 1.0,
    volume_db: float = 0.0,
    distortion: float = 0.0,
):
    member = interaction.user
    if not isinstance(member, discord.Member):
        await interaction.response.send_message("This command can only be used in the server.", ephemeral=True)
        return

    unlimited = has_unlimited_role(member)
    if custom_intro and not unlimited:
        await interaction.response.send_message(
            "You need the **UNLIMITED** role to use a custom intro.", ephemeral=True
        )
        return

    if not unlimited:
        remaining, reset_unix = get_remaining_uses(member.id)
        if remaining <= 0:
            await interaction.response.send_message(
                f"You have used all 5 daily uses. Resets **<t:{reset_unix}:R>** (or DM `@vxpev4` for unlimited).",
                ephemeral=True,
            )
            return

    if file.content_type and file.content_type.startswith("image/"):
        await interaction.response.send_message("Images are not allowed. Upload an audio or video file.", ephemeral=True)
        return

    if custom_intro and custom_intro.content_type and custom_intro.content_type.startswith("image/"):
        await interaction.response.send_message("Images are not allowed for custom intro.", ephemeral=True)
        return

    if custom_outro and custom_outro.content_type and custom_outro.content_type.startswith("image/"):
        await interaction.response.send_message("Images are not allowed for custom outro.", ephemeral=True)
        return

    await interaction.response.defer()

    os.makedirs("temp_work", exist_ok=True)
    ts = int(time.time() * 1000)
    in_path = f"temp_work/in_{member.id}_{ts}_{file.filename}"
    custom_intro_path = None
    custom_outro_path = None
    base_name = os.path.splitext(file.filename)[0]
    out_filename = f"{base_name}_stitched.mp3"
    out_path = f"temp_work/{out_filename}"

    try:
        await file.save(in_path)

        # Play intro1.mp3 / custom intro FIRST, then madebynyla.mp3 server intro
        intro_list = []
        if intro_preset and os.path.exists(intro_preset.value):
            intro_list.append(intro_preset.value)
        if custom_intro:
            custom_intro_path = f"temp_work/intro_{member.id}_{ts}_{custom_intro.filename}"
            await custom_intro.save(custom_intro_path)
            intro_list.append(custom_intro_path)
        if os.path.exists(DEFAULT_INTRO_FILE):
            intro_list.append(DEFAULT_INTRO_FILE)

        outro_list = []
        if outro_preset and os.path.exists(outro_preset.value):
            outro_list.append(outro_preset.value)
        if custom_outro:
            custom_outro_path = f"temp_work/outro_{member.id}_{ts}_{custom_outro.filename}"
            await custom_outro.save(custom_outro_path)
            outro_list.append(custom_outro_path)

        await asyncio.to_thread(
            render_stitched_audio_fast,
            in_path,
            out_path,
            intro_list,
            outro_list,
            pitch,
            volume_db,
            distortion,
        )

        if not unlimited:
            if bonus_uses[member.id] > 0:
                bonus_uses[member.id] -= 1
            else:
                user_uses[member.id].append(datetime.now(timezone.utc).timestamp())
            save_stats()

        remaining_after, _ = get_remaining_uses(member.id)
        uses_text = "Unlimited" if unlimited else f"{remaining_after}/{DAILY_LIMIT}"

        await interaction.followup.send(
            content=f"Done! Daily uses left: **{uses_text}**",
            file=discord.File(out_path, filename=out_filename),
            view=SaveFileView(),
        )
    except Exception as e:
        await interaction.followup.send(f"Processing failed: `{e}`", ephemeral=True)
    finally:
        for p in (in_path, out_path, custom_intro_path, custom_outro_path):
            if p and os.path.exists(p):
                os.remove(p)
@bot.tree.command(name="copyright_check", description="Check an audio or video file for copyright matches using Shazam")
@is_correct_channel()
@app_commands.describe(file="Audio or video file to scan for copyright")
async def copyright_check_cmd(interaction: discord.Interaction, file: discord.Attachment):
    if file.content_type and file.content_type.startswith("image/"):
        await interaction.response.send_message("Please upload an audio or video file.", ephemeral=True)
        return

    await interaction.response.defer()
    audio_bytes = await file.read()
    size_kb = round(len(audio_bytes) / 1024, 1)

    result = await query_shazam_apify(audio_bytes, file.filename)

    if "error" in result:
        embed = discord.Embed(
            title="[ ERROR ] Copyright Check Failed",
            description=f"Could not complete Shazam scan.\n```{result['error']}```",
            color=discord.Color.orange(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="Powered by Shazam via Apify")
        await interaction.followup.send(embed=embed)
        return

    if result.get("matched"):
        embed = discord.Embed(
            title="[ MATCH FOUND ] Copyright Detected",
            description=(
                "```SHAZAM RESULT : MATCH FOUND```\n"
                f"**Track:** `{result.get('title')}`\n"
                f"**Artist:** `{result.get('artist')}`\n\n"
                "This audio is likely copyrighted and may get moderated on Roblox."
            ),
            color=discord.Color.red(),
            timestamp=datetime.now(timezone.utc),
        )
        recommendation = "High copyright risk — edit pitch/speed or avoid uploading"
    else:
        embed = discord.Embed(
            title="[ CLEAR ] No Copyright Match",
            description=(
                "```SHAZAM RESULT : NO MATCH FOUND```\n"
                "Shazam could not identify this audio in its database.\n\n"
                "> This audio is likely safe to upload on Roblox.\n\n"
                "```- Note: \"no match\" does not guarantee 100% copyright-free.\n"
                "  Some lesser-known tracks may not be in Shazam's index.```"
            ),
            color=discord.Color.green(),
            timestamp=datetime.now(timezone.utc),
        )
        recommendation = "Safe to upload — monitor after publishing"

    embed.add_field(name="File", value=f"`{file.filename}`", inline=False)
    embed.add_field(name="Size", value=f"`{size_kb} KB`", inline=False)
    embed.add_field(name="Recommendation", value=f"`{recommendation}`", inline=False)
    embed.set_footer(text=f"{interaction.user.name} bypassing • Powered by Shazam via Apify")

    await interaction.followup.send(embed=embed)

if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("FATAL: DISCORD_TOKEN environment variable not set.")
    bot.run(token)
