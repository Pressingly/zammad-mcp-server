"""Per-ticket agent access: whether Zammad lets the caller change a ticket as an agent.

Zammad 7.3.1 decides per ticket what a write may change
(``TicketPolicy#agent_update_access?``: ``ticket.agent`` plus ``change``
access to the ticket's group). A caller without it, a customer or an agent
who reaches the ticket only as its customer or through a shared
organization, is treated as a customer on that ticket, and Zammad answers
200 while it:

- keeps only ``title``, ``state`` and custom attributes from ``PUT /tickets/:id``;
- saves every new article as a public customer note (``internal`` forced to
  false, an ``email`` type turned into ``note``).

Older Zammad versions decided this from the global ``ticket.agent``
permission, so the same check is safe on both.
"""

from __future__ import annotations

from zammad_mcp.client.errors import UnprocessableError
from zammad_mcp.tools.context import ZammadSession

PROBE_PATH = "/tickets/mass_update"


async def has_agent_change_access(session: ZammadSession, ticket_id: int) -> bool:
    """Ask Zammad whether the caller has agent change access to ``ticket_id``.

    ``POST /tickets/mass_update`` authorizes ``agent_update_access?`` on every
    listed ticket before it does anything and answers 422 when one fails
    (Zammad 6.1 and later). With no ``attributes`` and no ``article`` it
    changes nothing. Any other failure is raised for the tool to report.
    """
    try:
        await session.post(PROBE_PATH, {"ticket_ids": [ticket_id]})
    except UnprocessableError:
        return False
    return True


def customer_access_only(ticket_id: int) -> str:
    return (
        f"you reach ticket {ticket_id} only as a customer (your Zammad role has no change access to its group), "
        "so Zammad treats you as its customer there"
    )
