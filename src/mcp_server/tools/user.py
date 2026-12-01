from __future__ import annotations

from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from mcp_server.__generated__.schema import UserDetails, UserDetailsMe

from .helpers import execute_operation, watch_tools


@watch_tools.tool(annotations=ToolAnnotations(title='Get user details', read_only_hint=True, open_world_hint=False))
async def user_details() -> UserDetailsMe:
    """
    Get details about the currently authenticated user.

    Returns the user's ID, email, name, and superuser status.
    """
    result = await execute_operation(UserDetails, UserDetails.Arguments())

    if result.me is None:
        raise ToolError('Not authenticated or user not found')

    return result.me
