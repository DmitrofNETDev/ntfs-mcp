"""ntfs-mcp: an NTFS file index (MFT + USN journal, held in RAM) and the tools around it."""
import os

VERSION = "1.1.0"
SERVICE_NAME = "NtfsMcpIndex"
DEFAULT_PIPE = "ntfs-mcp"                 # the system service (admin install)
SYSTEM_SID = "S-1-5-18"
RUN_KEY_NAME = "NtfsMcpUserIndex"         # HKCU ...\Run entry of the per-user indexer (no-admin install)


def user_pipe_name(sid):
    """Pipe of the per-user indexer (no admin rights): one per Windows account."""
    return "ntfs-mcp-user-" + sid


def system_data_dir():
    return os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "ntfs-mcp")


def user_data_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(base, "ntfs-mcp")
