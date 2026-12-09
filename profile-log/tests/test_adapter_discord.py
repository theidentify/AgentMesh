import io
import json
import threading
import pytest
from agentmesh_log.adapters import discord

TOKEN = 'MTIzNDU2Nzg5MDEyMzQ1Njc4.GaBcDe.' + 'x' * 38
BOT = '111111111111111111'


class Answer(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): pass


class Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t


class Socket:
    """Frames are strings, or None for one quiet receive that advances the clock by the timeout."""
    def __init__(self, frames, clock): self.frames, self.clock, self.sent, self.timeouts = list(frames), clock, [], []
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def send(self, data): self.sent.append(json.loads(data))
    def recv(self, timeout=None):
        self.timeouts.append(timeout)
        if not self.frames: raise ConnectionError('closed')
        frame = self.frames.pop(0)
        if frame is None: self.clock.t += timeout; raise TimeoutError
        return frame


class Recorder:
    def __init__(self, answer='answer'): self.seen, self.answer = [], answer
    def handle(self, channel, user, text, shared=False): self.seen.append((channel, user, text, shared)); return self.answer


def opener_for(posted):
    def opener(request, timeout=None):
        assert request.headers['Authorization'] == 'Bot ' + TOKEN
        assert request.headers['User-agent'].startswith('DiscordBot (')
        if request.full_url.endswith('/gateway/bot'):
            assert request.get_method() == 'GET'; return Answer(b'{"url":"wss://gateway.discord.gg"}')
        posted.append((request.full_url, json.loads(request.data))); return Answer(b'{"id":"9"}')
    return opener


def frame(op, d=None, s=None, t=None): return json.dumps(dict(op=op, d=d, s=s, t=t))


def message(**over):
    seq = over.pop('s', 2)
    base = dict(id='500', channel_id='200', guild_id='300', type=0, content=f'<@{BOT}> tasks',
                author=dict(id='400'), mentions=[dict(id=BOT)])
    base.update(over); return frame(0, base, s=seq, t='MESSAGE_CREATE')


def gateway(adapter, frames, posted, urls=None):
    clock = Clock(); sock = Socket(frames, clock)
    def connect(url, **kw):
        if urls is not None: urls.append(url)
        return sock
    g = discord.DiscordGateway(adapter, TOKEN, opener=opener_for(posted), connect=connect, clock=clock, jitter=lambda: 0.5)
    return g, sock, clock


def test_messages():
    posted, urls, a = [], [], Recorder()
    frames = [frame(10, dict(heartbeat_interval=45000)),
              frame(0, dict(user=dict(id=BOT)), s=1, t='READY'),
              message(),
              message(id='501', content=f'<@!{BOT}>   recall   index  '),
              message(id='502', author=dict(id='401', bot=True)),          # bots
              message(id='503', webhook_id='7'),                           # webhooks
              message(id='504', guild_id=None),                            # direct messages
              message(id='505', type=7),                                   # system join message
              message(id='506', mentions=[dict(id='999')], content='<@999> tasks'),   # not for this bot
              message(id='507', channel_id='../x'),
              'not json', frame(7)]
    g, sock, _ = gateway(a, frames, posted, urls)
    g.session(threading.Event())
    assert urls == ['wss://gateway.discord.gg/?v=10&encoding=json']
    identify = sock.sent[0]
    assert identify['op'] == 2 and identify['d']['intents'] == 1 << 9 and identify['d']['token'] == TOKEN
    assert a.seen == [('200', '400', 'tasks', False), ('200', '400', 'recall   index', False)]
    assert [url for url, _ in posted] == ['https://discord.com/api/v10/channels/200/messages'] * 2
    body = posted[0][1]
    assert body['content'] == 'answer' and body['allowed_mentions'] == {'parse': []} and body['flags'] == 4
    assert body['message_reference'] == {'message_id': '500', 'fail_if_not_exists': False}


def test_silent_before_ready():
    posted, a = [], Recorder(answer=None)
    g, _, _ = gateway(a, [frame(10, dict(heartbeat_interval=45000)), message(),
                          frame(0, dict(user=dict(id=BOT)), s=1, t='READY'), message(), frame(9, False)], posted)
    g.session(threading.Event())
    assert len(a.seen) == 1 and posted == []                       # ignored before READY; None answer posts nothing


def test_heartbeat_zombie():
    posted = []
    frames = [frame(10, dict(heartbeat_interval=10000))] + [None] * 5 + [frame(11)] + [None] * 20
    g, sock, clock = gateway(Recorder(), frames, posted)
    g.session(threading.Event())
    beats = [m for m in sock.sent if m['op'] == 1]
    assert len(beats) == 2 and beats[0]['d'] is None              # first at 5 s (jitter 0.5) and acked; second at 15 s unacked
    assert all(t <= 1.0 for t in sock.timeouts[1:])               # stop is checked at least once a second
    assert clock.t == 25.0                                        # gave up at the next beat without an ack


def test_server_beat_long_reply():
    posted = []
    frames = [frame(10, dict(heartbeat_interval=45000)), frame(0, dict(user=dict(id=BOT)), s=5, t='READY'),
              frame(1), message(s=6), frame(7)]
    g, sock, _ = gateway(Recorder(answer='y' * 2500), frames, posted)
    g.session(threading.Event())
    assert {'op': 1, 'd': 5} in sock.sent
    assert len(posted[0][1]['content']) == 2000 and posted[0][1]['content'].endswith('…')


def test_failed_reply_keeps_session():
    calls = []
    def opener(request, timeout=None):
        if request.full_url.endswith('/gateway/bot'): return Answer(b'{"url":"wss://g.example"}')
        calls.append(1); raise OSError(TOKEN)
    clock = Clock(); a = Recorder()
    sock = Socket([frame(10, dict(heartbeat_interval=45000)), frame(0, dict(user=dict(id=BOT)), t='READY'),
                   message(), message(id='501'), frame(7)], clock)
    g = discord.DiscordGateway(a, TOKEN, opener=opener, connect=lambda url, **kw: sock, clock=clock, jitter=lambda: 0.5)
    g.session(threading.Event())
    assert len(calls) == 2 and len(a.seen) == 2


def test_refusals():
    with pytest.raises(discord.DiscordError): discord.DiscordGateway(Recorder(), 'xoxb-wrong', connect=lambda *a, **k: None)
    with pytest.raises(discord.DiscordError): discord.DiscordGateway(Recorder(), None, connect=lambda *a, **k: None)
    def failing(request, timeout=None): raise OSError(TOKEN)
    g = discord.DiscordGateway(Recorder(), TOKEN, opener=failing, connect=lambda *a, **k: None)
    with pytest.raises(discord.DiscordError) as error: g.gateway_url()
    assert TOKEN not in str(error.value) and 'MTIz' not in str(error.value)
    def odd(request, timeout=None): return Answer(b'{"url":"https://not-a-socket"}')
    with pytest.raises(discord.DiscordError):
        discord.DiscordGateway(Recorder(), TOKEN, opener=odd, connect=lambda *a, **k: None).gateway_url()
    clock = Clock()
    for hello in (frame(1), frame(10, dict(heartbeat_interval=5)), '[]'):
        sock = Socket([hello], clock)
        g = discord.DiscordGateway(Recorder(), TOKEN, opener=opener_for([]), connect=lambda url, **kw: sock, clock=clock)
        with pytest.raises(discord.DiscordError): g.session(threading.Event())


def test_run_backoff():
    sleeps, stop, attempts = [], threading.Event(), []
    def connect(url, **kw):
        attempts.append(1)
        if len(attempts) >= 4: stop.set()
        raise OSError('down')
    g = discord.DiscordGateway(Recorder(), TOKEN, opener=opener_for([]), connect=connect, sleep=sleeps.append)
    g.run(stop, max_backoff=4)
    assert sleeps == [1, 2, 4, 4]


def test_cli_discord():
    from agentmesh_log import cli
    args = cli.parser().parse_args(['adapter', 'discord', '--home', 'H', '--config', 'c.json', '--agent-key', 'k'])
    assert (args.command, args.action, args.config, args.agent_key) == ('adapter', 'discord', 'c.json', 'k')
    gateway = cli.adapter_transport('discord', Recorder(), {'AGENTMESH_DISCORD_BOT_TOKEN': TOKEN})
    assert isinstance(gateway, discord.DiscordGateway) and gateway.adapter.__class__ is Recorder
    with pytest.raises(discord.DiscordError) as error: cli.adapter_transport('discord', Recorder(), {'AGENTMESH_SLACK_BOT_TOKEN': 'xoxb-2'})
    assert 'AGENTMESH_DISCORD_BOT_TOKEN' in str(error.value)
    from agentmesh_log.adapters import slack
    env = {'AGENTMESH_SLACK_APP_TOKEN': 'xapp-1', 'AGENTMESH_SLACK_BOT_TOKEN': 'xoxb-2'}
    assert isinstance(cli.adapter_transport('slack', Recorder(), env), slack.SlackSocket)
    with pytest.raises(ValueError): cli.adapter_transport('line', Recorder(), env)
    assert 'allow_shared_channels' not in cli.ADAPTER_CONFIG['discord']   # Discord has no shared-channel signal
