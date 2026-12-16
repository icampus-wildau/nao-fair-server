"""Local readiness and library reference queries."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nao_fair.runtime import Runtime

API_VERSION = 3
"""3: no ``active_setup_id`` and no ``setup_*`` report fields (vschroeter/Zuruf#500)."""


def references(runtime: Runtime, category: str, item_id: str) -> dict:
    from nao_fair.scenarios import content_ids

    if category != "content":
        return {"applied": False, "scenarios": []}
    applied = runtime.applied
    used = item_id in (applied.system_prompt_id, applied.local_context_id, applied.personality_id, *applied.knowledge_ids)
    scenarios = [item for item in runtime.store.list_scenarios() if item_id in content_ids(item)]
    return {"applied": used, "scenarios": [{"id": item["id"], "name": item["name"]} for item in scenarios]}


async def system_report(runtime: Runtime, probe: bool = False) -> dict:
    connection = runtime.status()
    connected = connection['state'] == 'connected'
    nao_state = 'ready' if connected else 'disconnected'
    bridge_state = 'ready' if connected else 'unknown'
    stream_connected = None
    bridge_detail = ''
    if connected and runtime.driver is None:
        # What the session's bridge source last reported (robot.bridge_audio).
        read_status = getattr(runtime._link, 'bridge_status', None)
        status = read_status() if read_status else {'state': None, 'version': None, 'dropped_chunks': None}
        stream_connected = status['state'] == 'ready'
        bridge_state = 'ready' if stream_connected else 'waiting'
        if status['version']:
            bridge_detail += f" · Version {status['version']}"
        if status['dropped_chunks']:
            bridge_detail += f" · {status['dropped_chunks']} verworfene Audioblöcke"
    reachable = None
    if probe and connection['address'] and runtime.driver is None:
        from nao_fair.robot.probe import tcp_accepts, bridge_accepts
        ports = await asyncio.gather(*(tcp_accepts(connection['address'], port) for port in runtime.nao_ports))
        reachable = any(ports)
        nao_state = 'ready' if reachable else 'missing'
        bridge_state = ('ready' if await bridge_accepts(connection['address'], runtime.bridge_port) else 'missing') if reachable else 'blocked'
    if connected and stream_connected is False and bridge_state == 'ready':
        bridge_state = 'waiting'
    from nao_fair.programs import autostart_check
    checks = {
        'nao': {'state': nao_state, 'detail': connection.get('failure') or connection.get('address') or 'Keine Adresse verbunden.', 'action': 'address'},
        'bridge': {'state': bridge_state, 'detail': f'Mikrofonbrücke · Port {runtime.bridge_port}' + bridge_detail + (' · Audio-Stream wird verbunden.' if bridge_state == 'waiting' else ''), 'action': 'bridge'},
        'autostart': await autostart_check(runtime, connected=connected, reachable=reachable),
    }
    for slot in ('openai', 'gladia'):
        present = runtime.secrets.status(slot) != 'missing'
        checks[slot] = {'state': 'ready' if present else 'missing', 'detail': 'Schlüssel vorhanden; Cloud-Zugang nicht geprüft.' if present else 'Schlüssel fehlt.', 'action': 'keys'}
    return {'api_version': API_VERSION, 'started_at': runtime.started_at, 'checks': checks,
            'conversation_ready': connected and checks['bridge']['state'] == 'ready' and (not runtime.applied.llm_enabled or checks['openai']['state'] == 'ready') and (not runtime.applied.stt_enabled or checks['gladia']['state'] == 'ready')}
