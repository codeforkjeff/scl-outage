from .app import app
from .mcp_server import mount_mcp

mount_mcp(app)

application = app
