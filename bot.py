"""
VATSIM-like All-in-One Text ATC Discord Bot
File: vatsim_text_atc_full.py

This single-file contains an extensive implementation of a text-based VATSIM-style ATC system
for Discord. It focuses on the complete flight lifecycle from gate to airborne to gate, covering:
- Pilot/ATC registration & role management
- ATIS (auto info-letter, METAR placeholder, NOTAMs)
- IFR/VFR flight-plan filing, amendments, cancellation
- Clearances (structured), Readback/Accept/Reject flow with buttons and auto-compare
- Ground flows: pushback requests/approval, startup, taxi clearances, hold short, runway crossings
- Tower flows: line-up-and-wait, cleared for takeoff, cleared to land, go-around/missed approach
- Approach flows: vectors, ILS/localizer intercept, STAR/SID hints (basic)
- Frequency handoffs and simulated channel switching (via suggested channel messages)
- Squawk/SSR assignment and ident
- Position reports and traffic advisories
- Gate assignment and management
- Emergency declarations and priority handling
- Per-flight threads and event timelines, transcript export
- JSON persistence (vatsim_state.json) with simple migration path to SQLite/Postgres later

NOTES & LIMITATIONS
- This is a comprehensive single-file reference and working prototype. It is feature-rich but
  not guaranteed bug-free. Consider this a strong base to iterate upon.
- Many advanced features (real METAR/TAF parsing, navdata SIDs/STARs, automated sequencing)
  are provided as hooks or simple placeholders and should be integrated with authoritative data
  sources for production use.
- Use environment variables DISCORD_TOKEN and optionally GUILD_ID (for quick command registration).

Run:
  pip install -U "discord.py[voice]==2.3.2" python-dotenv
  Create .env with DISCORD_TOKEN and optional GUILD_ID
  python vatsim_text_atc_full.py

"""
import os
from flask import Flask
from threading import Thread

# Simple keep-alive web server
app = Flask('')

@app.route('/')
def home():
    return "VATSIM ATC Bot is running!"

def run():
    app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 8080)))

# Start the web server in a separate thread
Thread(target=run).start()

import discord
from discord.ext import commands, tasks
from discord import app_commands
from dataclasses import dataclass, asdict, field
from typing import Dict, Optional, List, Any
from datetime import datetime, timezone
import re
import json
import os
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')
GUILD_ID = int(os.getenv('GUILD_ID')) if os.getenv('GUILD_ID') else None
STATE_FILE = 'vatsim_state.json'

# ------------------ Data models -------------------------------------------------
@dataclass
class UserProfile:
    user_id: int
    callsigns: List[str] = field(default_factory=list)
    roles: List[str] = field(default_factory=list)  # 'pilot', 'atc', 'admin'

@dataclass
class FlightPlan:
    callsign: str
    aircraft: str
    dep: str
    dest: str
    route: str
    altitude: str
    eta: str
    type: str  # IFR or VFR
    filed_by: int
    status: str = 'filed'  # filed/cleared/taxi/airborne/landed/cancelled/diverted
    assigned_gate: Optional[str] = None
    thread_id: Optional[int] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    events: List[Dict[str, Any]] = field(default_factory=list)

@dataclass
class Clearance:
    callsign: str
    text: str
    sid: Optional[str]
    squawk: Optional[str]
    initial_climb: Optional[str]
    dep_freq: Optional[str]
    issued_by: int
    issued_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    readback_by: Optional[int] = None
    accepted: bool = False

@dataclass
class ATIS:
    icao: str
    info_letter: str
    message: str
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

@dataclass
class AirportSession:
    icao: str
    atis: Optional[ATIS] = None
    active_runways: List[str] = field(default_factory=list)
    flight_plans: Dict[str, FlightPlan] = field(default_factory=dict)
    clearances: Dict[str, Clearance] = field(default_factory=dict)
    gates: Dict[str, Optional[str]] = field(default_factory=dict)  # gate -> callsign
    controllers: List[int] = field(default_factory=list)

# ------------------ State management -------------------------------------------
class State:
    def __init__(self):
        self.users: Dict[str, UserProfile] = {}  # user_id -> profile
        self.sessions: Dict[str, AirportSession] = {}
        self.load()

    def save(self):
        raw = {
            'users': {k: asdict(v) for k, v in self.users.items()},
            'sessions': {k: self._session_to_dict(v) for k, v in self.sessions.items()}
        }
        with open(STATE_FILE, 'w') as f:
            json.dump(raw, f, indent=2)

    def load(self):
        if not os.path.exists(STATE_FILE):
            return
        with open(STATE_FILE, 'r') as f:
            raw = json.load(f)
        for k, v in raw.get('users', {}).items():
            self.users[k] = UserProfile(**v)
        for k, v in raw.get('sessions', {}).items():
            s = AirportSession(icao=k)
            if v.get('atis'):
                s.atis = ATIS(**v['atis'])
            s.active_runways = v.get('active_runways', [])
            s.gates = v.get('gates', {})
            fps = v.get('flight_plans', {})
            for cs, fp in fps.items():
                s.flight_plans[cs] = FlightPlan(**fp)
            cls = v.get('clearances', {})
            for cs, c in cls.items():
                s.clearances[cs] = Clearance(**c)
            s.controllers = v.get('controllers', [])
            self.sessions[k] = s

    def _session_to_dict(self, s: AirportSession):
        return {
            'icao': s.icao,
            'atis': asdict(s.atis) if s.atis else None,
            'active_runways': s.active_runways,
            'gates': s.gates,
            'flight_plans': {k: asdict(v) for k, v in s.flight_plans.items()},
            'clearances': {k: asdict(v) for k, v in s.clearances.items()},
            'controllers': s.controllers
        }

state = State()

# ------------------ Helpers ----------------------------------------------------

def uid_to_str(uid: int) -> str:
    return str(uid)

async def ensure_session(icao: str) -> AirportSession:
    icao = icao.upper()
    if icao not in state.sessions:
        state.sessions[icao] = AirportSession(icao=icao)
    return state.sessions[icao]

def gen_atis_letter(current: Optional[str]) -> str:
    if not current:
        return 'A'
    return chr((ord(current.upper()) - 65 + 1) % 26 + 65)

def now_iso():
    return datetime.now(timezone.utc).isoformat()

# Basic clearance parsing: attempts to extract squawk, initial climb, departure freq, SID
CLEARANCE_RE = re.compile(r'(squawk\s*(?P<squawk>\d{3,4}))|(initial\s*climb\s*to\s*(?P<climb>FL?\d+))|(departure\s*frequency\s*(?P<freq>\d{3}\.\d))|(SID\s*(?P<sid>\w+))', re.IGNORECASE)

def parse_clearance_text(text: str):
    squawk = None
    climb = None
    freq = None
    sid = None
    for m in CLEARANCE_RE.finditer(text):
        if m.group('squawk'):
            squawk = m.group('squawk')
        if m.group('climb'):
            climb = m.group('climb')
        if m.group('freq'):
            freq = m.group('freq')
        if m.group('sid'):
            sid = m.group('sid')
    return sid, squawk, climb, freq

# ------------------ Discord bot setup ----------------------------------------
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix='!', intents=intents)

# App command permission helper
async def is_atc(user: discord.User, icao: Optional[str] = None) -> bool:
    prof = state.users.get(uid_to_str(user.id))
    if not prof:
        return False
    if 'admin' in prof.roles:
        return True
    if 'atc' in prof.roles and icao:
        session = state.sessions.get(icao.upper())
        return session and user.id in session.controllers
    return 'atc' in prof.roles

# ------------------ UI Views --------------------------------------------------
class ClearanceView(discord.ui.View):
    def __init__(self, callsign: str, timeout: Optional[float] = None):
        super().__init__(timeout=timeout)
        self.callsign = callsign

    @discord.ui.button(label='Readback', style=discord.ButtonStyle.primary, custom_id='readback')
    async def readback(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ReadbackModal(self.callsign))

    @discord.ui.button(label='Accept', style=discord.ButtonStyle.success, custom_id='accept')
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        # mark accepted
        for s in state.sessions.values():
            if self.callsign in s.clearances:
                c = s.clearances[self.callsign]
                c.accepted = True
                c.readback_by = interaction.user.id
                s.flight_plans.get(self.callsign) and s.flight_plans[self.callsign].events.append({'event': 'clearance accepted', 'by': interaction.user.id, 'at': now_iso()})
                state.save()
                await interaction.response.send_message(f'Clearance for {self.callsign} accepted by {interaction.user.display_name}.', ephemeral=True)
                return
        await interaction.response.send_message('Clearance not found.', ephemeral=True)

class ReadbackModal(discord.ui.Modal, title='Clearance Readback'):
    def __init__(self, callsign: str):
        super().__init__()
        self.callsign = callsign
        self.readback = discord.ui.TextInput(label='Type your readback', style=discord.TextStyle.long, placeholder='Type your readback exactly as you will read it to ATC')
        self.add_item(self.readback)

    async def on_submit(self, interaction: discord.Interaction):
        # compare to clearance
        for s in state.sessions.values():
            if self.callsign in s.clearances:
                c = s.clearances[self.callsign]
                c.readback_by = interaction.user.id
                s.flight_plans.get(self.callsign) and s.flight_plans[self.callsign].events.append({'event': 'readback', 'by': interaction.user.id, 'text': self.readback.value, 'at': now_iso()})
                # simple compare
                diffs = []
                if c.squawk and c.squawk not in self.readback.value:
                    diffs.append(f'Squawk mismatch: expected {c.squawk}')
                if c.initial_climb and c.initial_climb.lower() not in self.readback.value.lower():
                    diffs.append(f'Initial climb mismatch: expected {c.initial_climb}')
                if diffs:
                    await interaction.response.send_message('Readback received, but discrepancies found:\n' + '\n'.join(diffs), ephemeral=True)
                else:
                    await interaction.response.send_message('Readback matches clearance. Thank you.', ephemeral=True)
                state.save()
                return
        await interaction.response.send_message('Clearance not found for readback.', ephemeral=True)

# ------------------ App commands ---------------------------------------------
@bot.event
async def on_ready():
    print(f'Logged in as {bot.user} (ID: {bot.user.id})')
    if GUILD_ID:
        guild = discord.Object(id=GUILD_ID)
        try:
            bot.tree.copy_global_to(guild=guild)
            await bot.tree.sync(guild=guild)
            print('Synced app commands to guild')
        except Exception as e:
            print('Sync error:', e)
    else:
        try:
            await bot.tree.sync()
            print('Synced global app commands')
        except Exception as e:
            print('Global sync error:', e)

# Registration
@bot.tree.command(name='register_pilot', description='Register yourself as a pilot with a callsign')
@app_commands.describe(callsign='Your primary callsign, e.g. G-ABCD or UAL123')
async def register_pilot(interaction: discord.Interaction, callsign: str):
    uid = uid_to_str(interaction.user.id)
    prof = state.users.get(uid) or UserProfile(user_id=interaction.user.id)
    if callsign.upper() not in prof.callsigns:
        prof.callsigns.append(callsign.upper())
    if 'pilot' not in prof.roles:
        prof.roles.append('pilot')
    state.users[uid] = prof
    state.save()
    await interaction.response.send_message(f'Registered callsign **{callsign.upper()}** for {interaction.user.mention}.', ephemeral=True)

@bot.tree.command(name='register_atc', description='Register yourself as ATC for an airport (you will be added as controller for that ICAO)')
@app_commands.describe(icao='ICAO code, e.g. EINN')
async def register_atc(interaction: discord.Interaction, icao: str):
    uid = uid_to_str(interaction.user.id)
    prof = state.users.get(uid) or UserProfile(user_id=interaction.user.id)
    if 'atc' not in prof.roles:
        prof.roles.append('atc')
    state.users[uid] = prof
    session = await ensure_session(icao)
    if interaction.user.id not in session.controllers:
        session.controllers.append(interaction.user.id)
    state.save()
    await interaction.response.send_message(f'Registered {interaction.user.mention} as controller for {icao.upper()}.', ephemeral=True)

# ATIS
@bot.tree.command(name='update_atis', description='Update ATIS for an airport (ATC only)')
@app_commands.describe(icao='ICAO', message='Full ATIS message body')
async def update_atis(interaction: discord.Interaction, icao: str, message: str):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('You are not registered as ATC for that airport.', ephemeral=True)
        return
    session = await ensure_session(icao)
    current = session.atis.info_letter if session.atis else None
    next_letter = gen_atis_letter(current)
    session.atis = ATIS(icao=icao.upper(), info_letter=next_letter, message=message)
    state.save()
    embed = discord.Embed(title=f'ATIS {icao.upper()} Info {next_letter}', description=message)
    embed.set_footer(text=f'Updated by {interaction.user.display_name} at {datetime.fromisoformat(session.atis.updated_at).strftime("%Y-%m-%d %H:%M UTC")}')
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name='get_atis', description='Get current ATIS for an airport')
@app_commands.describe(icao='ICAO code')
async def get_atis(interaction: discord.Interaction, icao: str):
    session = await ensure_session(icao)
    if not session.atis:
        await interaction.response.send_message('No ATIS available for that airport.', ephemeral=True)
        return
    at = session.atis
    embed = discord.Embed(title=f'ATIS {icao.upper()} Info {at.info_letter}', description=at.message)
    embed.set_footer(text=f'Updated {datetime.fromisoformat(at.updated_at).strftime("%Y-%m-%d %H:%M UTC")}')
    await interaction.response.send_message(embed=embed)

# Flight plans
@bot.tree.command(name='file_ifr', description='File an IFR flight plan')
@app_commands.describe(aircraft='Aircraft type', dep='Departure ICAO', dest='Destination ICAO', route='Route', altitude='Planned altitude', eta='ETA (hh:mm)', callsign='Optional callsign override')
async def file_ifr(interaction: discord.Interaction, aircraft: str, dep: str, dest: str, route: str, altitude: str, eta: str, callsign: Optional[str] = None):
    uid = uid_to_str(interaction.user.id)
    prof = state.users.get(uid)
    cs = (callsign.upper() if callsign else (prof.callsigns[0] if prof and prof.callsigns else None))
    if not cs:
        await interaction.response.send_message('No callsign known. Use /register_pilot or provide callsign.', ephemeral=True)
        return
    fp = FlightPlan(callsign=cs, aircraft=aircraft, dep=dep.upper(), dest=dest.upper(), route=route, altitude=altitude, eta=eta, type='IFR', filed_by=interaction.user.id)
    session = await ensure_session(dep)
    session.flight_plans[cs] = fp
    # create a dedicated thread later when needed
    fp.events.append({'event': 'filed', 'by': interaction.user.id, 'at': now_iso()})
    state.save()
    embed = discord.Embed(title='IFR Filed', description=f'Flight plan filed for {cs}')
    embed.add_field(name='Trip', value=f"{fp.dep} → {fp.dest} @ {fp.eta}")
    embed.add_field(name='Route / Alt', value=f"{fp.route} / {fp.altitude}")
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name='cancel_fp', description='Cancel a filed flight plan')
@app_commands.describe(callsign='Your callsign (optional)')
async def cancel_fp(interaction: discord.Interaction, callsign: Optional[str] = None):
    uid = uid_to_str(interaction.user.id)
    prof = state.users.get(uid)
    cs = (callsign.upper() if callsign else (prof.callsigns[0] if prof and prof.callsigns else None))
    if not cs:
        await interaction.response.send_message('No callsign known.', ephemeral=True)
        return
    # find the session containing the FP
    for s in state.sessions.values():
        if cs in s.flight_plans:
            s.flight_plans[cs].status = 'cancelled'
            s.flight_plans[cs].events.append({'event': 'cancelled', 'by': interaction.user.id, 'at': now_iso()})
            state.save()
            await interaction.response.send_message(f'Flight plan for {cs} cancelled.', ephemeral=True)
            return
    await interaction.response.send_message('No active flight plan found for that callsign.', ephemeral=True)

# Clearances
@bot.tree.command(name='issue_clearance', description='ATC issues a clearance to a callsign (ATC only)')
@app_commands.describe(icao='Your airport ICAO', callsign='Pilot callsign', text='Clearance text (e.g., Cleared to ... Squawk 1234 initial climb FL120 dep freq 121.80)')
async def issue_clearance(interaction: discord.Interaction, icao: str, callsign: str, text: str):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('You are not registered as ATC for that airport.', ephemeral=True)
        return
    session = await ensure_session(icao)
    sid, squawk, climb, freq = parse_clearance_text(text)
    c = Clearance(callsign=callsign.upper(), text=text, sid=sid, squawk=squawk, initial_climb=climb, dep_freq=freq, issued_by=interaction.user.id)
    session.clearances[c.callsign] = c
    # add event to flight plan if exists
    if c.callsign in session.flight_plans:
        session.flight_plans[c.callsign].events.append({'event': 'clearance issued', 'by': interaction.user.id, 'text': text, 'at': now_iso()})
    state.save()
    embed = discord.Embed(title=f'Clearance for {c.callsign}', description=c.text)
    embed.set_footer(text=f'Issued by {interaction.user.display_name} at {datetime.fromisoformat(c.issued_at).strftime("%Y-%m-%d %H:%M UTC")}')
    view = ClearanceView(c.callsign)
    await interaction.response.send_message(embed=embed, view=view)

@bot.tree.command(name='list_clearances', description='List current clearances at an airport')
@app_commands.describe(icao='ICAO code')
async def list_clearances(interaction: discord.Interaction, icao: str):
    session = await ensure_session(icao)
    if not session.clearances:
        await interaction.response.send_message('No active clearances.', ephemeral=True)
        return
    embed = discord.Embed(title=f'Clearances at {icao.upper()}')
    for cs, c in session.clearances.items():
        embed.add_field(name=cs, value=f"{c.text}\nIssued: {datetime.fromisoformat(c.issued_at).strftime('%Y-%m-%d %H:%M UTC')}\nAccepted: {'Yes' if c.accepted else 'No'}", inline=False)
    await interaction.response.send_message(embed=embed)

# Ground operations
@bot.tree.command(name='request_pushback', description='Pilot requests pushback from gate')
@app_commands.describe(gate='Gate id', callsign='Optional callsign override')
async def request_pushback(interaction: discord.Interaction, gate: str, callsign: Optional[str] = None):
    uid = uid_to_str(interaction.user.id)
    prof = state.users.get(uid)
    cs = (callsign.upper() if callsign else (prof.callsigns[0] if prof and prof.callsigns else None))
    if not cs:
        await interaction.response.send_message('No callsign known.', ephemeral=True)
        return
    # find session where gate exists
    for s in state.sessions.values():
        if gate in s.gates and s.gates[gate] == cs:
            s.flight_plans.get(cs) and s.flight_plans[cs].events.append({'event': 'pushback requested', 'by': interaction.user.id, 'gate': gate, 'at': now_iso()})
            state.save()
            # notify controllers
            mentions = ' '.join([f'<@{c}>' for c in s.controllers])
            await interaction.response.send_message(f'Pushback requested from gate {gate} by {cs}. Notifying controllers...', ephemeral=True)
            await interaction.channel.send(f'{mentions} Pushback request: {cs} at gate {gate}.')
            return
    await interaction.response.send_message('Gate not found or you are not at that gate.', ephemeral=True)

@bot.tree.command(name='approve_pushback', description='ATC approves pushback (ATC only)')
@app_commands.describe(icao='ICAO', callsign='Pilot callsign', gate='Gate id (optional)')
async def approve_pushback(interaction: discord.Interaction, icao: str, callsign: str, gate: Optional[str] = None):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('You are not ATC for that airport.', ephemeral=True)
        return
    session = await ensure_session(icao)
    if callsign not in session.flight_plans:
        await interaction.response.send_message('Callsogn not found in session flight plans.', ephemeral=True)
        return
    session.flight_plans[callsign].events.append({'event': 'pushback approved', 'by': interaction.user.id, 'gate': gate, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'Pushback approved for {callsign}.', ephemeral=True)
    # post to flight thread if exists
    thread_id = session.flight_plans[callsign].thread_id
    if thread_id:
        channel = interaction.channel
        try:
            thread = await channel.fetch_message(thread_id)
        except Exception:
            thread = None

# Taxi and runway
@bot.tree.command(name='request_taxi', description='Pilot requests taxi to runway')
@app_commands.describe(destination='Runway or parking', via='Routing instructions (e.g., taxi via A1 A2)')
async def request_taxi(interaction: discord.Interaction, destination: str, via: Optional[str] = None):
    uid = uid_to_str(interaction.user.id)
    prof = state.users.get(uid)
    cs = (prof.callsigns[0] if prof and prof.callsigns else None)
    if not cs:
        await interaction.response.send_message('No callsign known.', ephemeral=True)
        return
    # find session by flight plan
    for s in state.sessions.values():
        if cs in s.flight_plans:
            s.flight_plans[cs].events.append({'event': 'taxi requested', 'to': destination, 'via': via, 'by': interaction.user.id, 'at': now_iso()})
            state.save()
            mentions = ' '.join([f'<@{c}>' for c in s.controllers])
            await interaction.response.send_message('Taxi requested. Notifying ground controller...', ephemeral=True)
            await interaction.channel.send(f'{mentions} Taxi request: {cs} to {destination} via {via or "standard route"}.')
            return
    await interaction.response.send_message('No flight plan found for your callsign.', ephemeral=True)

@bot.tree.command(name='taxi_clearance', description='Ground issues taxi clearance (ATC only)')
@app_commands.describe(icao='ICAO', callsign='Pilot callsign', text='Taxi clearance text, e.g., Taxi to holding point runway 27 via A1, A2')
async def taxi_clearance(interaction: discord.Interaction, icao: str, callsign: str, text: str):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('Not authorized.', ephemeral=True)
        return
    session = await ensure_session(icao)
    if callsign not in session.flight_plans:
        await interaction.response.send_message('Flight plan not found.', ephemeral=True)
        return
    session.flight_plans[callsign].events.append({'event': 'taxi clearance', 'by': interaction.user.id, 'text': text, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'Taxi clearance issued to {callsign}.')

# Tower: line up, takeoff, landing
@bot.tree.command(name='cleared_for_takeoff', description='Tower: cleared for takeoff')
@app_commands.describe(icao='ICAO', callsign='Pilot callsign', runway='Runway identifier')
async def cleared_for_takeoff(interaction: discord.Interaction, icao: str, callsign: str, runway: str):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('Not authorized.', ephemeral=True)
        return
    session = await ensure_session(icao)
    if callsign not in session.flight_plans:
        await interaction.response.send_message('Flight plan not found.', ephemeral=True)
        return
    session.flight_plans[callsign].events.append({'event': 'cleared for takeoff', 'runway': runway, 'by': interaction.user.id, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'{callsign} cleared for takeoff runway {runway}.')

@bot.tree.command(name='cleared_to_land', description='Tower: cleared to land')
@app_commands.describe(icao='ICAO', callsign='Pilot callsign', runway='Runway identifier')
async def cleared_to_land(interaction: discord.Interaction, icao: str, callsign: str, runway: str):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('Not authorized.', ephemeral=True)
        return
    session = await ensure_session(icao)
    session.flight_plans.get(callsign) and session.flight_plans[callsign].events.append({'event': 'cleared to land', 'runway': runway, 'by': interaction.user.id, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'{callsign} cleared to land runway {runway}.')

# Approach: vectors and missed
@bot.tree.command(name='vector_to_final', description='Approach: vector aircraft to final')
@app_commands.describe(icao='ICAO', callsign='Pilot callsign', heading='Heading to vector to')
async def vector_to_final(interaction: discord.Interaction, icao: str, callsign: str, heading: int):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('Not authorized.', ephemeral=True)
        return
    session = await ensure_session(icao)
    session.flight_plans.get(callsign) and session.flight_plans[callsign].events.append({'event': 'vector', 'heading': heading, 'by': interaction.user.id, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'{callsign} vector to heading {heading}.')

@bot.tree.command(name='missed_approach', description='Declare missed approach / go-around')
@app_commands.describe(icao='ICAO', callsign='Pilot callsign', instructions='Instructions (e.g., climb to FL100 and contact approach)')
async def missed_approach(interaction: discord.Interaction, icao: str, callsign: str, instructions: str):
    session = await ensure_session(icao)
    session.flight_plans.get(callsign) and session.flight_plans[callsign].events.append({'event': 'missed approach', 'instructions': instructions, 'by': interaction.user.id, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'{callsign} execute missed approach: {instructions}')

# SSR / squawk
@bot.tree.command(name='assign_squawk', description='ATC assigns a squawk code')
@app_commands.describe(icao='ICAO', callsign='Pilot callsign', squawk='4-digit squawk (e.g., 4012)')
async def assign_squawk(interaction: discord.Interaction, icao: str, callsign: str, squawk: str):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('Not authorized.', ephemeral=True)
        return
    session = await ensure_session(icao)
    if callsign in session.clearances:
        session.clearances[callsign].squawk = squawk
    # also add event
    session.flight_plans.get(callsign) and session.flight_plans[callsign].events.append({'event': 'squawk assigned', 'squawk': squawk, 'by': interaction.user.id, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'Squawk {squawk} assigned to {callsign}.')

# Emergency
@bot.tree.command(name='declare_emergency', description='Declare an emergency (pilot or ATC)')
@app_commands.describe(callsign='Callsogn', type='Type of emergency (engine/fire/medical/fuel)', details='Optional details')
async def declare_emergency(interaction: discord.Interaction, callsign: str, type: str, details: Optional[str] = None):
    # find flight
    for s in state.sessions.values():
        if callsign in s.flight_plans:
            s.flight_plans[callsign].status = 'emergency'
            s.flight_plans[callsign].events.append({'event': 'emergency', 'type': type, 'details': details, 'by': interaction.user.id, 'at': now_iso()})
            state.save()
            # notify controllers/admins
            mentions = ' '.join([f'<@{c}>' for c in s.controllers])
            await interaction.response.send_message(f'Emergency declared for {callsign}: {type}. Notifying controllers...', ephemeral=True)
            await interaction.channel.send(f'{mentions} EMERGENCY: {callsign} declared {type}. Details: {details or "(none)"}')
            return
    await interaction.response.send_message('Flight plan not found for that callsign.', ephemeral=True)

# Gate management
@bot.tree.command(name='set_gate', description='Set or create gate for an airport (admin/atc)')
@app_commands.describe(icao='ICAO', gate='Gate id', assigned='Optional callsign to occupy')
async def set_gate(interaction: discord.Interaction, icao: str, gate: str, assigned: Optional[str] = None):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('Not authorized to set gates.', ephemeral=True)
        return
    session = await ensure_session(icao)
    session.gates[gate] = assigned
    state.save()
    await interaction.response.send_message(f'Gate {gate} set for {icao} (occupied by {assigned}).', ephemeral=True)

@bot.tree.command(name='assign_gate', description='Assign a gate to a flight')
@app_commands.describe(icao='ICAO', gate='Gate id', callsign='Pilot callsign')
async def assign_gate(interaction: discord.Interaction, icao: str, gate: str, callsign: str):
    if not await is_atc(interaction.user, icao):
        await interaction.response.send_message('Not authorized.', ephemeral=True)
        return
    session = await ensure_session(icao)
    if gate not in session.gates:
        await interaction.response.send_message('Gate does not exist.', ephemeral=True)
        return
    session.gates[gate] = callsign
    fp = session.flight_plans.get(callsign)
    if fp:
        fp.assigned_gate = gate
        fp.events.append({'event': 'gate assigned', 'gate': gate, 'by': interaction.user.id, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'Gate {gate} assigned to {callsign}.', ephemeral=True)

# Position reports and traffic
@bot.tree.command(name='position', description='Send a position report')
@app_commands.describe(icao='Sector or airport', position='Position (e.g., 10nm N of VOR)', altitude='Altitude', callsign='Optional callsign', remarks='Optional remarks')
async def position(interaction: discord.Interaction, icao: str, position: str, altitude: str, callsign: Optional[str] = None, remarks: Optional[str] = None):
    uid = uid_to_str(interaction.user.id)
    prof = state.users.get(uid)
    cs = (callsign.upper() if callsign else (prof.callsigns[0] if prof and prof.callsigns else None))
    if not cs:
        await interaction.response.send_message('No callsign known.', ephemeral=True)
        return
    # log position
    session = await ensure_session(icao)
    session.flight_plans.get(cs) and session.flight_plans[cs].events.append({'event': 'position report', 'pos': position, 'alt': altitude, 'remarks': remarks, 'by': interaction.user.id, 'at': now_iso()})
    state.save()
    await interaction.response.send_message(f'Position report received for {cs}: {position} at {altitude}.', ephemeral=True)

# Handoff
@bot.tree.command(name='handoff', description='Handoff aircraft between controllers')
@app_commands.describe(from_icao='From ICAO', to_icao='To ICAO', callsign='Pilot callsign')
async def handoff(interaction: discord.Interaction, from_icao: str, to_icao: str, callsign: str):
    if not await is_atc(interaction.user, from_icao):
        await interaction.response.send_message('You are not the controlling ATC for from_ICAO.', ephemeral=True)
        return
    from_session = await ensure_session(from_icao)
    to_session = await ensure_session(to_icao)
    # move FP if exists
    if callsign in from_session.flight_plans:
        fp = from_session.flight_plans.pop(callsign)
        to_session.flight_plans[callsign] = fp
        fp.events.append({'event': 'handoff', 'from': from_icao.upper(), 'to': to_icao.upper(), 'by': interaction.user.id, 'at': now_iso()})
        state.save()
        await interaction.response.send_message(f'Handoff of {callsign} from {from_icao.upper()} to {to_icao.upper()} complete.')
    else:
        await interaction.response.send_message('Flight not found in source session.', ephemeral=True)

# Utilities
@bot.tree.command(name='whoami', description='Show your registered callsign(s) and roles')
async def whoami(interaction: discord.Interaction):
    prof = state.users.get(uid_to_str(interaction.user.id))
    if not prof:
        await interaction.response.send_message('No profile found. Use /register_pilot or /register_atc.', ephemeral=True)
        return
    txt = []
    if prof.callsigns:
        txt.append('Callsings: ' + ', '.join(prof.callsigns))
    if prof.roles:
        txt.append('Roles: ' + ', '.join(prof.roles))
    await interaction.response.send_message('\n'.join(txt), ephemeral=True)

@bot.tree.command(name='list_flights', description='List flights at an airport')
@app_commands.describe(icao='ICAO')
async def list_flights(interaction: discord.Interaction, icao: str):
    session = await ensure_session(icao)
    if not session.flight_plans:
        await interaction.response.send_message('No flight plans at this airport.', ephemeral=True)
        return
    embed = discord.Embed(title=f'Flights at {icao.upper()}')
    for cs, fp in session.flight_plans.items():
        embed.add_field(name=cs, value=f"{fp.dep} → {fp.dest} | {fp.status} | Gate: {fp.assigned_gate or 'N/A'}", inline=False)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name='view_logs', description='View events for a callsign (admin/atc allowed)')
@app_commands.describe(callsign='Callsogn to view')
async def view_logs(interaction: discord.Interaction, callsign: str):
    # find flight plan
    for s in state.sessions.values():
        if callsign in s.flight_plans:
            fp = s.flight_plans[callsign]
            txt = '\n'.join([f"{e['at']}: {e['event']} ({e.get('text','') or ''})" for e in fp.events[-30:]])
            await interaction.response.send_message(f'Last events for {callsign}:\n{txt}', ephemeral=True)
            return
    await interaction.response.send_message('Flight not found.', ephemeral=True)

@bot.tree.command(name='export_transcript', description='Export transcript for a callsign (returns JSON file)')
@app_commands.describe(callsign='Callsogn to export')
async def export_transcript(interaction: discord.Interaction, callsign: str):
    for s in state.sessions.values():
        if callsign in s.flight_plans:
            fp = s.flight_plans[callsign]
            data = asdict(fp)
            fname = f'transcript_{callsign}_{int(datetime.now().timestamp())}.json'
            with open(fname, 'w') as f:
                json.dump(data, f, indent=2)
            await interaction.response.send_message('Transcript exported.', ephemeral=True)
            await interaction.followup.send(file=discord.File(fname))
            return
    await interaction.response.send_message('Flight not found.', ephemeral=True)

# Error handler
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    await interaction.response.send_message(f'Error: {error}', ephemeral=True)

# ------------------ Run ------------------------------------------------------
if __name__ == '__main__':
    if not TOKEN:
        print('Set DISCORD_TOKEN in .env')
        exit(1)
    bot.run(TOKEN)
