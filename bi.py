"""Links to the existing BI tools (SSAS, Power BI), read from environment variables.

The portal only links to these tools. It never contacts the servers, so it
cannot tell whether they are deployed or running: a configured link means
"someone set this URL", not "this server is up".

Environment variables (all optional; see .env.example):

    SSAS_SERVER, SSAS_DATABASE           Analysis Services connection details
    SSAS_CUBES                           comma-separated cube names, as deployed
    SSAS_LINK_<n>_NAME / _URL / _DESCRIPTION   optional browser endpoints
    POWERBI_WORKSPACE_URL                Power BI workspace
    POWERBI_DASHBOARD_<n>_NAME / _URL / _DESCRIPTION

Numbered entries can have gaps (1, 2, 5). Only http:// and https:// URLs are
accepted, so a misconfigured value can never become a javascript: link.
"""
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

MISSING = "missing"
INVALID = "invalid"

# Characters that would let a value break out of an OLE DB connection string.
_UNSAFE_CONNECTION_CHARS = re.compile(r'[;"\'\x00-\x1f]')


@dataclass(frozen=True)
class BiLink:
    name: str
    env_key: str              # the variable that holds (or should hold) the URL
    url: str = None           # set only when the value is a valid http(s) URL
    description: str = ""
    problem: str = None       # None, MISSING or INVALID

    @property
    def host(self):
        return urlsplit(self.url).netloc if self.url else ""


STATUS_LABELS = {"configured": "Configured", "partial": "Partly configured",
                 "not_configured": "Not configured"}


@dataclass
class BiService:
    key: str
    title: str
    tool: str
    portal: object            # BiLink, or None when the tool has no web portal
    items: list
    item_label: str
    setup_hint: str
    extra: dict = field(default_factory=dict)

    @property
    def links(self):
        return ([self.portal] if self.portal else []) + list(self.items)

    @property
    def configured_count(self):
        return sum(1 for link in self.links if link.url) + self.extra.get("configured_count", 0)

    @property
    def problem_count(self):
        return sum(1 for link in self.links if link.problem == INVALID) \
            + self.extra.get("problem_count", 0)

    @property
    def expected_count(self):
        return len(self.links) + self.extra.get("expected_count", 0)

    @property
    def status_label(self):
        return STATUS_LABELS[self.status]

    @property
    def status(self):
        """'configured', 'partial' or 'not_configured', from the settings only."""
        if self.configured_count == 0:
            return "not_configured"
        if self.configured_count < self.expected_count or self.problem_count:
            return "partial"
        return "configured"


def clean_url(value):
    """(url, problem) for a raw setting: the URL if it is a usable http(s) link."""
    value = (value or "").strip()
    if not value:
        return None, MISSING
    parts = urlsplit(value)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc \
            or any(c.isspace() or ord(c) < 32 for c in value):
        return None, INVALID
    return value, None


def _link(env, key, name, description=""):
    url, problem = clean_url(env.get(key))
    return BiLink(name=name, env_key=key, url=url,
                  description=(description or "").strip(), problem=problem)


def numbered_links(env, prefix, default_label):
    """Links from <prefix>_<n>_NAME / _URL / _DESCRIPTION, ordered by n.

    An entry counts when its NAME or URL is set, so a named entry with no URL
    is listed as not configured instead of disappearing.
    """
    pattern = re.compile(rf"^{re.escape(prefix)}_(\d+)_(NAME|URL|DESCRIPTION)$")
    numbers = set()
    for key, value in env.items():
        match = pattern.match(key)
        if match and match.group(2) in ("NAME", "URL") and (value or "").strip():
            numbers.add(int(match.group(1)))
    links = []
    for n in sorted(numbers):
        base = f"{prefix}_{n}"
        name = (env.get(f"{base}_NAME") or "").strip() or f"{default_label} {n}"
        links.append(_link(env, f"{base}_URL", name, env.get(f"{base}_DESCRIPTION")))
    return links


def _connection_value(env, key):
    """(value, problem) for an SSAS connection setting."""
    value = (env.get(key) or "").strip()
    if not value:
        return None, MISSING
    if _UNSAFE_CONNECTION_CHARS.search(value):
        return None, INVALID
    return value, None


def ssas_settings(env):
    server, server_problem = _connection_value(env, "SSAS_SERVER")
    database, database_problem = _connection_value(env, "SSAS_DATABASE")
    cubes = []
    for name in (env.get("SSAS_CUBES") or "").split(","):
        name = name.strip()
        if name and name not in cubes and not any(ord(c) < 32 for c in name):
            cubes.append(name)
    return {
        "server": server, "server_problem": server_problem,
        "database": database, "database_problem": database_problem,
        "cubes": cubes,
        "connectable": bool(server and database),
    }


def load_bi_links(env):
    """All BI settings, as {key: BiService}, from a mapping such as os.environ."""
    ssas = ssas_settings(env)
    connection_problems = sum(1 for p in (ssas["server_problem"], ssas["database_problem"])
                              if p == INVALID)
    # Two settings beyond the links: the connection (server + database) and the cube list.
    ssas["expected_count"] = 2
    ssas["configured_count"] = int(ssas["connectable"]) + int(bool(ssas["cubes"]))
    ssas["problem_count"] = connection_problems

    return {
        "ssas": BiService(
            key="ssas", title="SSAS cubes", tool="SQL Server Analysis Services (Multidimensional)",
            portal=None,  # Multidimensional has no web interface of its own
            items=numbered_links(env, "SSAS_LINK", "Link"),
            item_label="Browser links",
            setup_hint="Set SSAS_SERVER, SSAS_DATABASE and SSAS_CUBES",
            extra=ssas),
        "powerbi": BiService(
            key="powerbi", title="Power BI dashboards", tool="Power BI",
            portal=_link(env, "POWERBI_WORKSPACE_URL", "Power BI workspace",
                         "All dashboards and reports in the workspace."),
            items=numbered_links(env, "POWERBI_DASHBOARD", "Dashboard"),
            item_label="Dashboards",
            setup_hint="Set POWERBI_WORKSPACE_URL and POWERBI_DASHBOARD_1_NAME / "
                       "POWERBI_DASHBOARD_1_URL"),
    }


def odc_filename(database, cube):
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{database}_{cube}").strip("_")
    return f"{safe or 'cube'}.odc"


def odc_document(server, database, cube):
    """An Office Data Connection file that opens one cube in an Excel PivotTable.

    It uses Windows authentication (Integrated Security=SSPI) and holds no
    credentials. server/database must come from ssas_settings(), which rejects
    characters that could alter the connection string.
    """
    if _UNSAFE_CONNECTION_CHARS.search(server or "") or _UNSAFE_CONNECTION_CHARS.search(database or ""):
        raise ValueError("unsafe SSAS connection setting")
    connection = (f"Provider=MSOLAP;Integrated Security=SSPI;Persist Security Info=True;"
                  f"Data Source={server};Initial Catalog={database}")
    title = escape(f"{database} - {cube}")
    return f"""<html xmlns:o="urn:schemas-microsoft-com:office:office" xmlns="http://www.w3.org/TR/REC-html40">
<head>
<meta http-equiv=Content-Type content="text/x-ms-odc; charset=utf-8">
<meta name=ProgId content=ODC.Cube>
<meta name=SourceType content=OLEDB>
<title>{title}</title>
<xml id=docprops><o:DocumentProperties xmlns:o="urn:schemas-microsoft-com:office:office" xmlns="http://www.w3.org/TR/REC-html40">
<o:Name>{title}</o:Name>
</o:DocumentProperties></xml>
<xml id=msodc><odc:OfficeDataConnection xmlns:odc="urn:schemas-microsoft-com:office:odc" xmlns="http://www.w3.org/TR/REC-html40">
<odc:Connection odc:Type="OLEDB">
<odc:ConnectionString>{escape(connection)}</odc:ConnectionString>
<odc:CommandType>Cube</odc:CommandType>
<odc:CommandText>{escape(cube)}</odc:CommandText>
</odc:Connection>
</odc:OfficeDataConnection></xml>
</head>
</html>
"""
