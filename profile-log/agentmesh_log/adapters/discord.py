"""Discord over the Gateway: the adapter opens an outbound WebSocket to Discord, so, as with Slack Socket Mode, nothing
on the internet calls into this device and no interactions endpoint, tunnel or public URL is needed.

The bot token comes from the environment only (``AGENTMESH_DISCORD_BOT_TOKEN``). It is never written to disk, logged,
or put in error text. The bot asks for the ``GUILD_MESSAGES`` intent alone: Discord delivers the text of messages that
mention the bot without the privileged Message Content intent, so the adapter never sees other conversation.

Only server (guild) messages from people that mention the bot get a reply; bots, webhooks, direct messages and system
messages are ignored. The reply is posted as a Discord reply to the message, with every mention disabled and link
embeds suppressed. Channel IDs are global in Discord, so the channel map alone decides the scope; a thread has its own
channel ID and is answered only if it is mapped itself.
"""
import json
import random
import re
import time
import urllib.parse
import urllib.request

API = 'https://discord.com/api/v10'
VERSION = 'v=10&encoding=json'
USER_AGENT = 'DiscordBot (https://github.com/theidentify/AgentMesh, 1)'
INTENTS = 1 << 9                         # GUILD_MESSAGES only; no privileged intents
MAX_MESSAGE = 2000                       # Discord's limit on a message's content
SUPPRESS_EMBEDS = 1 << 2
MESSAGE_TYPES = (0, 19)                  # DEFAULT, REPLY
TOKEN = re.compile(r'[A-Za-z0-9_-]{20,128}\.[A-Za-z0-9_-]{4,64}\.[A-Za-z0-9_-]{20,128}')
SNOWFLAKE = re.compile(r'[0-9]{1,20}')
# Gateway opcodes
DISPATCH, HEARTBEAT, IDENTIFY, RECONNECT, INVALID_SESSION, HELLO, HEARTBEAT_ACK = 0, 1, 2, 7, 9, 10, 11


class DiscordError(RuntimeError): pass


def _request(method, path, token, payload=None, *, opener=urllib.request.urlopen):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(API + path, data=data, method=method,
                                     headers={'Authorization': 'Bot ' + token, 'User-Agent': USER_AGENT,
                                              'Content-Type': 'application/json; charset=utf-8'})
    try:
        with opener(request, timeout=15) as response: answer = json.loads(response.read(1 << 20))
    except Exception: raise DiscordError('discord request failed') from None   # never echo tokens or bodies
    if not isinstance(answer, dict): raise DiscordError('discord gave no object')
    return answer


def _fit(text):
    return text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE - 1] + '…'


class DiscordGateway:
    def __init__(self, adapter, bot_token, *, opener=urllib.request.urlopen, connect=None, sleep=time.sleep,
                 clock=time.monotonic, jitter=random.random):
        if not (type(bot_token) is str and TOKEN.fullmatch(bot_token)):
            raise DiscordError('AGENTMESH_DISCORD_BOT_TOKEN must be a Discord bot token')
        if connect is None:
            from websockets.sync.client import connect
        self.adapter, self._token, self.opener, self.connect = adapter, bot_token, opener, connect
        self.sleep, self.clock, self.jitter = sleep, clock, jitter
        self.user_id = None

    def gateway_url(self):
        url = _request('GET', '/gateway/bot', self._token, opener=self.opener).get('url')
        if type(url) is not str or not url.startswith('wss://') or '?' in url: raise DiscordError('discord gave no gateway URL')
        return url.rstrip('/') + '/?' + VERSION

    def reply(self, channel, message, text):
        _request('POST', '/channels/' + urllib.parse.quote(channel, safe='') + '/messages', self._token,
                 {'content': _fit(text), 'message_reference': {'message_id': message, 'fail_if_not_exists': False},
                  'allowed_mentions': {'parse': []}, 'flags': SUPPRESS_EMBEDS}, opener=self.opener)

    def message(self, data):
        author = data.get('author') or {}
        if author.get('bot') or author.get('system') or data.get('webhook_id') or not data.get('guild_id'): return
        if data.get('type', 0) not in MESSAGE_TYPES or self.user_id is None: return
        channel, user, message = data.get('channel_id'), author.get('id'), data.get('id')
        if not all(type(v) is str and SNOWFLAKE.fullmatch(v) for v in (channel, user, message)): return
        if not any(isinstance(m, dict) and m.get('id') == self.user_id for m in data.get('mentions') or []): return
        text = re.sub(r'<@!?' + self.user_id + '>', '', data.get('content') or '').strip()
        answer = self.adapter.handle(channel, user, text, shared=False)
        if answer: self.reply(channel, message, answer)

    def dispatch(self, kind, data):
        if not isinstance(data, dict): return
        if kind == 'READY':
            user = (data.get('user') or {}).get('id')
            self.user_id = user if type(user) is str and SNOWFLAKE.fullmatch(user) else None
        elif kind == 'MESSAGE_CREATE': self.message(data)

    def session(self, stop):
        """One gateway session; returns when Discord asks to reconnect, invalidates the session, misses a heartbeat
        acknowledgement, or ``stop`` is set. A closed socket raises, and ``run`` reconnects with backoff."""
        self.user_id = None
        with self.connect(self.gateway_url(), open_timeout=15, close_timeout=5, max_size=1 << 20) as socket:
            hello = json.loads(socket.recv(timeout=30))
            if not isinstance(hello, dict) or not isinstance(hello.get('d'), dict): raise DiscordError('discord gave no hello')
            interval = hello['d'].get('heartbeat_interval')
            if hello.get('op') != HELLO or type(interval) not in (int, float) or not 1000 <= interval <= 600_000:
                raise DiscordError('discord gave no hello')
            interval /= 1000
            socket.send(json.dumps({'op': IDENTIFY, 'd': {'token': self._token, 'intents': INTENTS,
                                                          'properties': {'os': 'agentmesh', 'browser': 'agentmesh', 'device': 'agentmesh'}}}))
            seq, acked, beat = None, True, self.clock() + interval * self.jitter()
            while not stop.is_set():
                if self.clock() >= beat:
                    if not acked: return                 # zombie connection: reconnect
                    socket.send(json.dumps({'op': HEARTBEAT, 'd': seq})); acked, beat = False, beat + interval
                    continue
                try: raw = socket.recv(timeout=min(max(beat - self.clock(), 0.0), 1.0))
                except TimeoutError: continue
                try: frame = json.loads(raw)
                except ValueError: continue
                if not isinstance(frame, dict): continue
                op = frame.get('op')
                if op == DISPATCH:
                    if type(frame.get('s')) is int: seq = frame['s']
                    try: self.dispatch(frame.get('t'), frame.get('d'))
                    except DiscordError: continue        # one failed reply never ends the session
                elif op == HEARTBEAT: socket.send(json.dumps({'op': HEARTBEAT, 'd': seq}))
                elif op == HEARTBEAT_ACK: acked = True
                elif op in (RECONNECT, INVALID_SESSION): return

    def run(self, stop, *, max_backoff=60):
        backoff = 1
        while not stop.is_set():
            try: self.session(stop); backoff = 1
            except Exception: self.sleep(backoff); backoff = min(backoff * 2, max_backoff)
            else:
                if not stop.is_set(): self.sleep(1 + 4 * self.jitter())   # Discord asks for 1–5 s before identifying again
