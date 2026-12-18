# Built with help from Claude, an AI assistant
import asyncio
import getpass
import os
import socket
import subprocess
import sys
import time

import discord
import psutil
from discord import app_commands
from discord.ext import tasks

# The token is typed in when the bot starts, so it's never saved in this file
TOKEN = os.getenv("DISCORD_TOKEN") or getpass.getpass("Paste your bot token, then press Enter: ")

# Alert limits: change these numbers if you like
CPU_LIMIT = 90        # percent
RAM_LIMIT = 90        # percent
LATENCY_LIMIT = 300   # milliseconds
COOLDOWN = 600        # seconds before the same alert repeats

# Never quit these: Terminal is running the bot, and Finder is part of macOS
SKIP_APPS = ("Finder.app", "Terminal.app", "iTerm.app", "Python")

client = discord.Client(intents=discord.Intents.default())
tree = app_commands.CommandTree(
    client,
    allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
    allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
)


@tree.command(name="ping", description="Check that the bot is alive")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! {round(client.latency * 1000)} ms")


def network_latency():
    try:
        start = time.perf_counter()
        with socket.create_connection(("1.1.1.1", 443), timeout=3):
            return f"{(time.perf_counter() - start) * 1000:.0f} ms"
    except OSError:
        return "no connection"


def run_applescript(script):
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=20)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


def mac_open_apps():
    output = run_applescript(
        '''set out to ""
tell application "System Events"
    repeat with p in (every process whose background only is false)
        set out to out & POSIX path of (application file of p) & linefeed
    end repeat
end tell
return out'''
    )
    paths = [line.rstrip("/") for line in output.splitlines() if line]
    return [p for p in paths if not any(skip in p for skip in SKIP_APPS)]


def app_name(path):
    return os.path.splitext(os.path.basename(path))[0]


def mac_restart_app(path):
    try:
        # A normal quit, so apps can still ask you to save your work
        run_applescript(f'tell application "{path}" to quit')
        for _ in range(20):
            time.sleep(0.5)
            if run_applescript(f'application "{path}" is running') == "false":
                subprocess.run(["open", path], check=True)
                return True
    except (RuntimeError, subprocess.SubprocessError):
        pass
    return False


# Windows programs to leave alone: the desktop, system windows and the bot's terminal
WINDOWS_SKIP = ("explorer", "windowsterminal", "cmd", "powershell", "pwsh", "conhost",
                "python", "py", "applicationframehost", "systemsettings", "textinputhost")


def run_powershell(script):
    script = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n" + script
    result = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                            capture_output=True, encoding="utf-8", timeout=30)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


def windows_open_apps():
    output = run_powershell(
        "Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.Path } "
        "| ForEach-Object { $_.Path }"
    )
    # Microsoft Store apps (in WindowsApps) can't be reopened this way, so skip them
    return sorted({p for p in output.splitlines()
                   if p and "\\WindowsApps\\" not in p and app_name(p).lower() not in WINDOWS_SKIP})


def windows_restart_app(path):
    quoted = "'" + path.replace("'", "''") + "'"
    script = f"""
$app = {quoted}
Get-Process | Where-Object {{ $_.Path -eq $app -and $_.MainWindowHandle -ne 0 }} |
    ForEach-Object {{ $null = $_.CloseMainWindow() }}
foreach ($i in 1..20) {{
    if (-not (Get-Process | Where-Object {{ $_.Path -eq $app }})) {{
        Start-Process -FilePath $app -ErrorAction Stop
        'restarted'
        break
    }}
    Start-Sleep -Milliseconds 500
}}
"""
    try:
        return run_powershell(script) == "restarted"
    except (RuntimeError, subprocess.SubprocessError):
        return False


# Pick the right method for this computer
if sys.platform == "win32":
    open_apps, restart_app = windows_open_apps, windows_restart_app
else:
    open_apps, restart_app = mac_open_apps, mac_restart_app


def restart_all(paths):
    failed = [app_name(p) for p in paths if not restart_app(p)]
    message = f"Restarted {len(paths) - len(failed)} of {len(paths)} apps."
    if failed:
        message += " Could not restart: " + ", ".join(failed)
    return message


def system_report():
    cpu = psutil.cpu_percent(interval=1)
    ram = psutil.virtual_memory()
    processes = [p.info for p in psutil.process_iter(["name", "memory_info"]) if p.info["memory_info"]]
    processes.sort(key=lambda p: p["memory_info"].rss, reverse=True)
    top = "\n".join(f"{p['name']}: {p['memory_info'].rss / 1024**2:.0f} MB" for p in processes[:5])
    return (
        f"**CPU usage:** {cpu}%\n"
        f"**RAM usage:** {ram.percent}%\n"
        f"**Network latency:** {network_latency()}\n"
        f"**Running processes:** {len(psutil.pids())}\n"
        f"**Top 5 by memory:**\n{top}"
    )


async def is_owner(interaction):
    owner = (await client.application_info()).owner
    if interaction.user.id == owner.id:
        return True
    await interaction.response.send_message("Not allowed.", ephemeral=True)
    return False


@tree.command(name="status", description="Show this computer's stats")
async def status(interaction: discord.Interaction):
    # Only the person who owns the bot can see this
    if not await is_owner(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    await interaction.followup.send(await asyncio.to_thread(system_report), ephemeral=True)


class ConfirmRestart(discord.ui.View):
    def __init__(self, paths):
        super().__init__(timeout=60)
        self.paths = paths

    @discord.ui.button(label="Restart them", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await is_owner(interaction):
            return
        self.stop()
        await interaction.response.edit_message(content="Restarting...", view=None)
        result = await asyncio.to_thread(restart_all, self.paths)
        await interaction.followup.send(result, ephemeral=True)


@tree.command(name="restart", description="Restart all open apps")
async def restart(interaction: discord.Interaction):
    if not await is_owner(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    try:
        paths = await asyncio.to_thread(open_apps)
    except (RuntimeError, subprocess.SubprocessError) as error:
        await interaction.followup.send(f"Could not list apps: {error}"[:1900])
        return
    if not paths:
        await interaction.followup.send("No apps to restart.")
        return
    names = ", ".join(app_name(p) for p in paths)
    await interaction.followup.send(f"Restart these apps? {names}", view=ConfirmRestart(paths))


last_alert = {}


@tasks.loop(seconds=30)
async def monitor():
    cpu = await asyncio.to_thread(psutil.cpu_percent, 5)
    ram = psutil.virtual_memory().percent
    latency = await asyncio.to_thread(network_latency)

    problems = {}
    if cpu > CPU_LIMIT:
        problems["cpu"] = f"CPU usage is {cpu}%"
    if ram > RAM_LIMIT:
        problems["ram"] = f"RAM usage is {ram}%"
    if latency == "no connection" or int(latency.split()[0]) > LATENCY_LIMIT:
        problems["network"] = f"Network latency: {latency}"

    for key, text in problems.items():
        if time.monotonic() - last_alert.get(key, -COOLDOWN) < COOLDOWN:
            continue
        try:
            owner = (await client.application_info()).owner
            await owner.send(f"⚠️ {text}")
            last_alert[key] = time.monotonic()
        except Exception as error:
            print(f"Could not send alert: {error}")


@monitor.before_loop
async def before_monitor():
    await client.wait_until_ready()


@client.event
async def on_ready():
    # Make the commands show up in your server right away
    await tree.sync()
    for guild in client.guilds:
        await tree.sync(guild=guild)  # removes the old server-only copies
    if not monitor.is_running():
        monitor.start()
    print(f"Online as {client.user}")


client.run(TOKEN.strip())
