#!/usr/bin/env python3
"""
Tableau Workbook (.twb) Parser for Strategy/MicroStrategy Migration

Parses a Tableau .twb (XML) or .twbx (ZIP+XML) file and extracts:
- Data sources (connections, tables, joins)
- Columns (dimensions, measures, calculated fields)
- Parameters
- Worksheets (mark types, shelves, encodings, filters)
- Dashboards (layout zones, sizes, filter actions)
- Actions (filter, highlight, URL, go-to-sheet)

Outputs a structured JSON inventory suitable for driving the migration
to Strategy Cloud dossiers.

Usage:
    python tableau_parser.py <path_to_twb_or_twbx> [--output inventory.json]
"""

try:
    import defusedxml.ElementTree as ET
    _DEFUSED_XML = True
except ImportError:
    import xml.etree.ElementTree as ET
    _DEFUSED_XML = False
import json
import zipfile
import sys
import os
import re
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional

# Upper bound for workbook XML size (50 MB) to mitigate Zip Bombs / memory exhaustion
MAX_XML_BYTES = 50 * 1024 * 1024
_FORBIDDEN_XML_DECL = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


# ─────────────────────────────────────────────
# Data Classes
# ─────────────────────────────────────────────

@dataclass
class TableInfo:
    name: str
    schema: str = ""
    alias: str = ""
    connection_type: str = ""

@dataclass
class JoinInfo:
    left_table: str
    right_table: str
    left_key: str
    right_key: str
    join_type: str = "inner"

@dataclass
class ColumnInfo:
    name: str
    caption: str = ""
    datatype: str = ""
    role: str = ""           # dimension | measure
    type: str = ""           # quantitative | ordinal | nominal
    calculation: str = ""    # formula if calculated field
    default_aggregation: str = ""
    is_calculated: bool = False
    is_lod: bool = False
    is_table_calc: bool = False
    lod_type: str = ""       # FIXED | INCLUDE | EXCLUDE
    hidden: bool = False
    semantic_role: str = ""  # e.g., [geographical] for geo fields

@dataclass
class ParameterInfo:
    name: str
    caption: str = ""
    datatype: str = ""
    current_value: str = ""
    allowable_values: str = ""  # all | list | range
    value_list: list = field(default_factory=list)
    range_min: str = ""
    range_max: str = ""
    range_step: str = ""

@dataclass
class EncodingInfo:
    channel: str     # color | size | text | detail | tooltip | shape | label
    field: str = ""
    field_caption: str = ""
    type: str = ""   # dimension | measure

@dataclass
class FilterInfo:
    field: str
    field_caption: str = ""
    filter_type: str = ""     # categorical | quantitative | relative-date
    include_values: list = field(default_factory=list)
    exclude_values: list = field(default_factory=list)
    min_value: str = ""
    max_value: str = ""
    is_context_filter: bool = False
    scope: str = ""           # worksheet | datasource

@dataclass
class WorksheetInfo:
    name: str
    datasource: str = ""
    datasource_caption: str = ""
    mark_type: str = "Automatic"
    rows: list = field(default_factory=list)
    columns: list = field(default_factory=list)
    encodings: list = field(default_factory=list)
    filters: list = field(default_factory=list)
    used_fields: list = field(default_factory=list)
    sort_fields: list = field(default_factory=list)
    # Strategy mapping (filled during translation)
    strategy_viz_type: str = ""

@dataclass
class DashboardZone:
    name: str
    zone_type: str = ""       # viz | filter | text | blank | legend | title | paramctrl
    worksheet_ref: str = ""   # which worksheet this zone displays
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    # Grid position (computed from pixel positions)
    grid_col_start: int = 1
    grid_col_end: int = 12
    grid_row_start: int = 1
    grid_row_end: int = 6

@dataclass
class ActionInfo:
    name: str
    action_type: str = ""     # filter | highlight | url | goto-sheet
    source_worksheet: str = ""
    target_worksheets: list = field(default_factory=list)
    source_field: str = ""
    target_field: str = ""
    url_template: str = ""

@dataclass
class DashboardInfo:
    name: str
    width: int = 1400
    height: int = 900
    zones: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    filters: list = field(default_factory=list)

@dataclass
class DataSourceInfo:
    name: str
    caption: str = ""
    connection_class: str = ""
    server: str = ""
    dbname: str = ""
    schema: str = ""
    tables: list = field(default_factory=list)
    joins: list = field(default_factory=list)
    columns: list = field(default_factory=list)
    parameters: list = field(default_factory=list)
    custom_sql: str = ""
    is_extract: bool = False

@dataclass
class MigrationInventory:
    source_file: str = ""
    tableau_version: str = ""
    data_sources: list = field(default_factory=list)
    worksheets: list = field(default_factory=list)
    dashboards: list = field(default_factory=list)
    parameters: list = field(default_factory=list)
    complexity_score: int = 0
    complexity_level: str = ""
    migration_notes: list = field(default_factory=list)
    strategy_recommendations: list = field(default_factory=list)


# ─────────────────────────────────────────────
# Mark Type → Strategy Viz Mapping
# ─────────────────────────────────────────────

MARK_TO_STRATEGY_VIZ = {
    "Automatic": "auto",
    "Bar": "vertical_bar",
    "Line": "line",
    "Area": "area",
    "Circle": "scatter",
    "Square": "heat_map",
    "Text": "grid",
    "Map": "map",
    "Pie": "pie",
    "Gantt Bar": "horizontal_bar",
    "Polygon": "map_shape",
    "Shape": "scatter",
    "SankeyMark": "not_supported",
}


# ─────────────────────────────────────────────
# LOD Detection
# ─────────────────────────────────────────────

LOD_PATTERN = re.compile(
    r'\{\s*(FIXED|INCLUDE|EXCLUDE)\s+.*?\s*:\s*.*?\}',
    re.IGNORECASE | re.DOTALL
)

TABLE_CALC_FUNCTIONS = {
    'RUNNING_SUM', 'RUNNING_AVG', 'RUNNING_MIN', 'RUNNING_MAX', 'RUNNING_COUNT',
    'WINDOW_SUM', 'WINDOW_AVG', 'WINDOW_MIN', 'WINDOW_MAX', 'WINDOW_COUNT',
    'WINDOW_MEDIAN', 'WINDOW_VAR', 'WINDOW_STDEV', 'WINDOW_PERCENTILE',
    'INDEX', 'FIRST', 'LAST', 'SIZE', 'RANK', 'RANK_DENSE', 'RANK_MODIFIED',
    'RANK_PERCENTILE', 'RANK_UNIQUE', 'LOOKUP', 'PREVIOUS_VALUE', 'TOTAL',
    'SCRIPT_BOOL', 'SCRIPT_INT', 'SCRIPT_REAL', 'SCRIPT_STR',
    'MODEL_QUANTILE', 'MODEL_PERCENTILE', 'MODEL_EXTENSION_BOOL',
}


def detect_lod(formula: str) -> tuple[bool, str]:
    """Check if a formula contains an LOD expression and return its type."""
    match = LOD_PATTERN.search(formula)
    if match:
        return True, match.group(1).upper()
    return False, ""


def detect_table_calc(formula: str) -> bool:
    """Check if a formula contains table calculation functions."""
    upper = formula.upper()
    return any(fn in upper for fn in TABLE_CALC_FUNCTIONS)


# ─────────────────────────────────────────────
# Utility: Extract field name from Tableau ref
# ─────────────────────────────────────────────

def clean_field_ref(ref: str) -> str:
    """
    Clean a Tableau field reference like '[federated.abc].[Field Name]'
    into just 'Field Name'.
    """
    if not ref:
        return ""
    # Remove datasource prefix: [ds_name].[field] → [field]
    parts = ref.split('].[')
    if len(parts) > 1:
        field_part = parts[-1].rstrip(']')
    else:
        field_part = ref.strip('[]')
    # Remove special prefixes
    for prefix in [':Measure Names', 'Measure Names', 'Measure Values',
                   ':Measure Values', 'Number of Records', ':']:
        if field_part.startswith(prefix):
            return field_part
    return field_part.strip('[]').lstrip(':')


def extract_datasource_name(ref: str) -> str:
    """Extract datasource internal name from a field reference."""
    if '].[' in ref:
        return ref.split('].[')[0].strip('[')
    return ""


# ─────────────────────────────────────────────
# Main Parser
# ─────────────────────────────────────────────

class TableauParser:
    def __init__(self, filepath: str):
        self.filepath = filepath
        self.tree = None
        self.root = None
        self.inventory = MigrationInventory(source_file=filepath)

    def parse(self) -> MigrationInventory:
        """Main entry point: parse the workbook and return inventory."""
        self._load_xml()
        self._parse_version()
        self._parse_datasources()
        self._parse_parameters()
        self._parse_worksheets()
        self._parse_dashboards()
        self._compute_complexity()
        self._generate_recommendations()
        return self.inventory

    def _parse_xml_bytes(self, raw_bytes: bytes):
        """Parse XML bytes safely, rejecting oversized files and DTD/ENTITY declarations."""
        if len(raw_bytes) > MAX_XML_BYTES:
            raise ValueError(f"Workbook XML exceeds maximum safe size ({MAX_XML_BYTES} bytes)")
        if not _DEFUSED_XML and _FORBIDDEN_XML_DECL.search(raw_bytes):
            raise ValueError("Refusing to parse XML containing DOCTYPE or ENTITY declarations")
        self.root = ET.fromstring(raw_bytes)
        self.tree = ET.ElementTree(self.root)

    def _load_xml(self):
        """Load XML from .twb or extract safely from .twbx."""
        path = Path(self.filepath)

        if path.suffix.lower() == '.twbx':
            with zipfile.ZipFile(self.filepath, 'r') as z:
                twb_infos = [info for info in z.infolist() if info.filename.endswith('.twb')]
                if not twb_infos:
                    raise ValueError("No .twb file found inside .twbx archive")
                target_info = twb_infos[0]
                if target_info.file_size > MAX_XML_BYTES:
                    raise ValueError(
                        f"Archive entry {target_info.filename!r} exceeds maximum safe size ({MAX_XML_BYTES} bytes)"
                    )
                with z.open(target_info) as f:
                    raw_bytes = f.read(MAX_XML_BYTES + 1)
                    self._parse_xml_bytes(raw_bytes)
                    self.inventory.migration_notes.append(
                        f"Extracted {target_info.filename} from .twbx archive. "
                        "Check for .hyper extract files that may contain transformed data."
                    )
        elif path.suffix.lower() == '.twb':
            if path.stat().st_size > MAX_XML_BYTES:
                raise ValueError(f"Workbook file exceeds maximum safe size ({MAX_XML_BYTES} bytes)")
            self._parse_xml_bytes(path.read_bytes())
        else:
            raise ValueError(f"Unsupported file type: {path.suffix}")

    def _parse_version(self):
        """Extract Tableau version."""
        self.inventory.tableau_version = self.root.get('version', 'unknown')

    # ── Data Sources ──────────────────────────

    def _parse_datasources(self):
        """Parse all data sources including connections, columns, and calculations."""
        datasources_el = self.root.find('datasources')
        if datasources_el is None:
            return

        for ds_el in datasources_el.findall('datasource'):
            ds_name = ds_el.get('name', '')
            ds_caption = ds_el.get('caption', ds_name)

            # Skip the "Parameters" virtual datasource
            if ds_name == 'Parameters':
                self._parse_parameters_from_datasource(ds_el)
                continue

            ds = DataSourceInfo(
                name=ds_name,
                caption=ds_caption
            )

            # Parse connection
            conn_el = ds_el.find('.//connection')
            if conn_el is not None:
                ds.connection_class = conn_el.get('class', '')
                ds.server = conn_el.get('server', '')
                ds.dbname = conn_el.get('dbname', '')
                ds.schema = conn_el.get('schema', '')

                # Check for extract
                if 'extract' in ds.connection_class.lower() or 'hyper' in ds.connection_class.lower():
                    ds.is_extract = True
                    self.inventory.migration_notes.append(
                        f"Data source '{ds_caption}' uses a Tableau extract. "
                        "Identify the original source connection for Strategy migration."
                    )

                # Look for named connection inside
                named_conn = conn_el.find('.//named-connection/connection')
                if named_conn is not None:
                    ds.connection_class = named_conn.get('class', ds.connection_class)
                    ds.server = named_conn.get('server', ds.server)
                    ds.dbname = named_conn.get('dbname', ds.dbname)

                # Parse tables and joins from relations
                self._parse_relations(conn_el, ds)

                # Check for custom SQL
                for rel in conn_el.iter('relation'):
                    if rel.get('type') == 'text':
                        ds.custom_sql = (rel.text or '').strip()
                        self.inventory.migration_notes.append(
                            f"Data source '{ds_caption}' uses Custom SQL. "
                            "Consider materializing as a view in the warehouse."
                        )

            # Parse columns (dimensions, measures, calculated fields)
            for col_el in ds_el.findall('column'):
                col = self._parse_column(col_el)
                if col:
                    ds.columns.append(col)

            # Parse semantic-roles and aliases for additional context
            self._parse_aliases(ds_el, ds)

            self.inventory.data_sources.append(ds)

    def _parse_relations(self, conn_el, ds: DataSourceInfo):
        """Parse table relations (single tables and joins)."""
        for rel in conn_el.iter('relation'):
            rel_type = rel.get('type', '')

            if rel_type == 'table':
                table_name = rel.get('table', rel.get('name', ''))
                # Clean table reference: [schema].[table] → table
                clean_name = table_name.strip('[]')
                schema = ""
                if '.' in clean_name:
                    parts = clean_name.split('.')
                    schema = parts[0].strip('[]')
                    clean_name = parts[-1].strip('[]')

                ds.tables.append(TableInfo(
                    name=clean_name,
                    schema=schema,
                    alias=rel.get('name', clean_name),
                    connection_type=ds.connection_class
                ))

            elif rel_type == 'join':
                join_type = rel.get('join', 'inner')
                # Join clauses are in child <clause> elements
                clause = rel.find('.//clause/expression')
                left_key = ""
                right_key = ""
                if clause is not None:
                    ops = clause.findall('.//expression[@op="="]')
                    for op in ops:
                        refs = op.findall('expression')
                        if len(refs) >= 2:
                            left_key = refs[0].get('op', '')
                            right_key = refs[1].get('op', '')

                # Get the two child relations
                child_rels = rel.findall('relation')
                left_table = child_rels[0].get('name', '') if len(child_rels) > 0 else ""
                right_table = child_rels[1].get('name', '') if len(child_rels) > 1 else ""

                if left_table or right_table:
                    ds.joins.append(JoinInfo(
                        left_table=left_table,
                        right_table=right_table,
                        left_key=left_key,
                        right_key=right_key,
                        join_type=join_type
                    ))

    def _parse_column(self, col_el) -> Optional[ColumnInfo]:
        """Parse a single column element."""
        name = col_el.get('name', '')
        if not name:
            return None

        col = ColumnInfo(
            name=name.strip('[]'),
            caption=col_el.get('caption', ''),
            datatype=col_el.get('datatype', ''),
            role=col_el.get('role', ''),
            type=col_el.get('type', ''),
            default_aggregation=col_el.get('default-aggregation', ''),
            hidden=col_el.get('hidden', 'false').lower() == 'true',
            semantic_role=col_el.get('semantic-role', '')
        )

        # Check for calculation
        calc_el = col_el.find('calculation')
        if calc_el is not None:
            formula = calc_el.get('formula', '')
            col.calculation = formula
            col.is_calculated = True

            # Detect LOD
            is_lod, lod_type = detect_lod(formula)
            col.is_lod = is_lod
            col.lod_type = lod_type

            # Detect table calculation
            col.is_table_calc = detect_table_calc(formula)

        return col

    def _parse_aliases(self, ds_el, ds: DataSourceInfo):
        """Parse column aliases for display name mapping."""
        aliases_el = ds_el.find('aliases')
        if aliases_el is not None:
            alias_map = {}
            for alias in aliases_el.findall('alias'):
                key = alias.get('key', '')
                value = alias.get('value', '')
                if key and value:
                    alias_map[key] = value
            # Note: aliases are stored but not directly needed for migration

    # ── Parameters ────────────────────────────

    def _parse_parameters(self):
        """Parse parameters from the workbook level."""
        # Parameters are also found as a special datasource named "Parameters"
        pass  # Handled in _parse_parameters_from_datasource

    def _parse_parameters_from_datasource(self, ds_el):
        """Parse parameter definitions from the Parameters pseudo-datasource."""
        for col_el in ds_el.findall('column'):
            name = col_el.get('name', '').strip('[]')
            caption = col_el.get('caption', name)
            datatype = col_el.get('datatype', 'string')
            param_type = col_el.get('param-domain-type', 'any')

            param = ParameterInfo(
                name=name,
                caption=caption,
                datatype=datatype,
                allowable_values=param_type
            )

            # Parse range/list from child elements
            range_el = col_el.find('range')
            if range_el is not None:
                param.range_min = range_el.get('min', '')
                param.range_max = range_el.get('max', '')
                param.range_step = range_el.get('granularity', '')

            # Parse value list
            members = col_el.find('members')
            if members is not None:
                for member in members.findall('member'):
                    val = member.get('value', '')
                    if val:
                        param.value_list.append(val)

            # Current value from calculation
            calc_el = col_el.find('calculation')
            if calc_el is not None:
                param.current_value = calc_el.get('formula', '').strip('"')

            self.inventory.parameters.append(param)

    # ── Worksheets ────────────────────────────

    def _parse_worksheets(self):
        """Parse all worksheet definitions."""
        worksheets_el = self.root.find('worksheets')
        if worksheets_el is None:
            return

        for ws_el in worksheets_el.findall('worksheet'):
            ws = WorksheetInfo(name=ws_el.get('name', ''))

            table_el = ws_el.find('table')
            if table_el is None:
                self.inventory.worksheets.append(ws)
                continue

            view_el = table_el.find('view')
            if view_el is not None:
                # Get datasource reference
                ds_refs = view_el.find('datasources')
                if ds_refs is not None:
                    for ds in ds_refs.findall('datasource'):
                        caption = ds.get('caption', '')
                        name = ds.get('name', '')
                        if caption:
                            ws.datasource_caption = caption
                            ws.datasource = name
                        elif not ws.datasource:
                            ws.datasource = name

                # Parse rows shelf
                rows_el = view_el.find('rows')
                if rows_el is not None and rows_el.text:
                    ws.rows = [clean_field_ref(f.strip()) for f in rows_el.text.split(')') if '[' in f]
                    if not ws.rows and rows_el.text.strip():
                        ws.rows = [clean_field_ref(rows_el.text.strip())]

                # Parse cols shelf
                cols_el = view_el.find('cols')
                if cols_el is not None and cols_el.text:
                    ws.columns = [clean_field_ref(f.strip()) for f in cols_el.text.split(')') if '[' in f]
                    if not ws.columns and cols_el.text.strip():
                        ws.columns = [clean_field_ref(cols_el.text.strip())]

                # Parse mark type
                mark_el = view_el.find('.//mark')
                if mark_el is not None:
                    ws.mark_type = mark_el.get('class', 'Automatic')

                # Parse filters
                for filter_el in view_el.findall('.//filter'):
                    filt = self._parse_filter(filter_el)
                    if filt:
                        ws.filters.append(filt)

                # Collect used fields from datasource-dependencies
                for dep in view_el.findall('.//datasource-dependencies'):
                    for col in dep.findall('column'):
                        field_name = col.get('name', '').strip('[]')
                        if field_name and field_name not in ws.used_fields:
                            ws.used_fields.append(field_name)

            # Parse encodings from panes
            for pane in table_el.findall('.//pane'):
                enc_el = pane.find('encodings')
                if enc_el is not None:
                    for channel in ['color', 'size', 'text', 'detail', 'tooltip', 'shape', 'label', 'lod']:
                        channel_el = enc_el.find(channel)
                        if channel_el is not None:
                            field_ref = channel_el.get('column', '')
                            ws.encodings.append(EncodingInfo(
                                channel=channel,
                                field=clean_field_ref(field_ref),
                                type=channel_el.get('type', '')
                            ))

            # Parse sort
            for sort_el in table_el.findall('.//sort'):
                sort_field = clean_field_ref(sort_el.get('column', ''))
                sort_dir = sort_el.get('direction', 'ASC')
                if sort_field:
                    ws.sort_fields.append({"field": sort_field, "direction": sort_dir})

            # Map to Strategy viz type
            ws.strategy_viz_type = MARK_TO_STRATEGY_VIZ.get(ws.mark_type, 'auto')

            self.inventory.worksheets.append(ws)

    def _parse_filter(self, filter_el) -> Optional[FilterInfo]:
        """Parse a filter element."""
        field_ref = filter_el.get('column', '')
        if not field_ref:
            return None

        filt = FilterInfo(
            field=clean_field_ref(field_ref),
            filter_type=filter_el.get('type', 'categorical'),
            is_context_filter='context' in (filter_el.get('class', '') or '').lower()
        )

        # Include/exclude values
        for groupfilter in filter_el.findall('.//groupfilter'):
            func = groupfilter.get('function', '')
            member = groupfilter.get('member', '')
            if func == 'member' and member:
                filt.include_values.append(member.strip('"'))
            elif func == 'union':
                for gf in groupfilter.findall('groupfilter'):
                    m = gf.get('member', '')
                    if m:
                        filt.include_values.append(m.strip('"'))

        # Range values
        min_el = filter_el.find('.//min')
        max_el = filter_el.find('.//max')
        if min_el is not None:
            filt.min_value = min_el.get('value', '')
        if max_el is not None:
            filt.max_value = max_el.get('value', '')

        return filt

    # ── Dashboards ────────────────────────────

    def _parse_dashboards(self):
        """Parse all dashboard definitions."""
        dashboards_el = self.root.find('dashboards')
        if dashboards_el is None:
            return

        for db_el in dashboards_el.findall('dashboard'):
            dash = DashboardInfo(name=db_el.get('name', ''))

            # Parse size
            size_el = db_el.find('size')
            if size_el is not None:
                dash.width = int(size_el.get('maxwidth', size_el.get('value', '1400')).replace('px', ''))
                dash.height = int(size_el.get('maxheight', '900').replace('px', ''))

            # Parse zones (layout regions)
            self._parse_zones(db_el, dash)

            # Parse actions
            self._parse_actions(db_el, dash)

            self.inventory.dashboards.append(dash)

    def _parse_zones(self, db_el, dash: DashboardInfo):
        """Recursively parse dashboard zones for layout."""
        for zone in db_el.iter('zone'):
            zone_name = zone.get('name', '')
            zone_type_raw = zone.get('type-v2', zone.get('type', ''))

            # Map zone types
            zone_type = 'viz'
            if 'filter' in zone_type_raw.lower() or 'filter' in zone_name.lower():
                zone_type = 'filter'
            elif 'text' in zone_type_raw.lower() or 'title' in zone_type_raw.lower():
                zone_type = 'text'
            elif 'blank' in zone_type_raw.lower():
                zone_type = 'blank'
            elif 'legend' in zone_type_raw.lower():
                zone_type = 'legend'
            elif 'paramctrl' in zone_type_raw.lower():
                zone_type = 'parameter'

            # Get position
            x = int(zone.get('x', '0'))
            y = int(zone.get('y', '0'))
            w = int(zone.get('w', '0'))
            h = int(zone.get('h', '0'))

            if w == 0 and h == 0:
                continue  # Skip container zones without dimensions

            # Compute grid position (Strategy uses ~12-column grid)
            total_w = dash.width or 1400
            total_h = dash.height or 900
            grid_cols = 12
            grid_rows = max(6, int(total_h / 150))  # ~150px per grid row

            dz = DashboardZone(
                name=zone_name,
                zone_type=zone_type,
                worksheet_ref=zone_name,  # zone name usually matches worksheet name
                x=x, y=y, w=w, h=h,
                grid_col_start=max(1, round(x / total_w * grid_cols) + 1),
                grid_col_end=min(grid_cols, round((x + w) / total_w * grid_cols) + 1),
                grid_row_start=max(1, round(y / total_h * grid_rows) + 1),
                grid_row_end=min(grid_rows, round((y + h) / total_h * grid_rows) + 1),
            )

            dash.zones.append(dz)

    def _parse_actions(self, db_el, dash: DashboardInfo):
        """Parse dashboard filter/highlight/URL actions."""
        # Actions can be at workbook level too
        for action_el in self.root.iter('action'):
            action_name = action_el.get('name', action_el.get('caption', ''))

            # Determine action type from command attribute or child elements
            command = action_el.get('command', '').lower()
            if 'filter' in command or action_el.find('.//command[@name="filter"]') is not None:
                action_type = 'filter'
            elif 'highlight' in command:
                action_type = 'highlight'
            elif 'url' in command:
                action_type = 'url'
            else:
                action_type = 'unknown'

            act = ActionInfo(
                name=action_name,
                action_type=action_type
            )

            # Source/target worksheets
            source = action_el.find('.//source')
            if source is not None:
                act.source_worksheet = source.get('worksheet', '')

            for target in action_el.findall('.//target'):
                ws = target.get('worksheet', '')
                if ws:
                    act.target_worksheets.append(ws)

            dash.actions.append(act)

    # ── Complexity Scoring ────────────────────

    def _compute_complexity(self):
        """Calculate migration complexity score."""
        score = 0

        # Count calculated fields
        calc_fields = []
        lod_count = 0
        table_calc_count = 0
        for ds in self.inventory.data_sources:
            for col in ds.columns:
                if col.is_calculated:
                    calc_fields.append(col)
                    if col.is_lod:
                        lod_count += 1
                    if col.is_table_calc:
                        table_calc_count += 1

        score += len(calc_fields) * 2
        score += lod_count * 5
        score += table_calc_count * 4
        score += len(self.inventory.parameters) * 2
        score += len(self.inventory.data_sources) * 3

        # Count actions across all dashboards
        total_actions = sum(len(d.actions) for d in self.inventory.dashboards)
        score += total_actions * 2

        # Custom SQL
        custom_sql_count = sum(1 for ds in self.inventory.data_sources if ds.custom_sql)
        score += custom_sql_count * 5

        # Extracts
        extract_count = sum(1 for ds in self.inventory.data_sources if ds.is_extract)
        score += extract_count * 3

        self.inventory.complexity_score = score

        if score <= 10:
            self.inventory.complexity_level = "Simple"
        elif score <= 30:
            self.inventory.complexity_level = "Moderate"
        elif score <= 60:
            self.inventory.complexity_level = "Complex"
        else:
            self.inventory.complexity_level = "Enterprise"

    # ── Recommendations ───────────────────────

    def _generate_recommendations(self):
        """Generate Strategy migration recommendations based on parsed content."""
        recs = self.inventory.strategy_recommendations

        # Semantic layer recommendation
        calc_count = sum(
            1 for ds in self.inventory.data_sources
            for col in ds.columns if col.is_calculated
        )
        if calc_count > 0:
            recs.append(
                f"Found {calc_count} calculated fields. Define these as metrics/attributes "
                "in Strategy's semantic layer for single-source-of-truth governance."
            )

        # LOD recommendation
        lod_count = sum(
            1 for ds in self.inventory.data_sources
            for col in ds.columns if col.is_lod
        )
        if lod_count > 0:
            recs.append(
                f"Found {lod_count} LOD expressions. Strategy's metric dimensionality system "
                "handles these natively — define level metrics instead of per-report LODs."
            )

        # Parameter recommendation
        if self.inventory.parameters:
            recs.append(
                f"Found {len(self.inventory.parameters)} parameters. Convert to Strategy "
                "prompts or selectors for user-driven filtering."
            )

        # Extract recommendation
        extract_sources = [ds for ds in self.inventory.data_sources if ds.is_extract]
        if extract_sources:
            names = ", ".join(ds.caption or ds.name for ds in extract_sources)
            recs.append(
                f"Data sources using extracts: {names}. Strategy connects to live data — "
                "identify original source connections and verify warehouse access."
            )

        # Multi-source recommendation
        if len(self.inventory.data_sources) > 1:
            recs.append(
                f"Workbook uses {len(self.inventory.data_sources)} data sources. "
                "Consider consolidating into a single Strategy dataset with JOINs, "
                "or use multi-source dataset capability."
            )

        # Cross-filter recommendation
        total_actions = sum(
            len(d.actions) for d in self.inventory.dashboards
        )
        if total_actions > 0:
            recs.append(
                f"Found {total_actions} dashboard actions. Strategy dossiers support "
                "cross-filtering through page selectors and panel interactions. "
                "If all panels share the same dataset, cross-filtering is automatic."
            )

        # Table calc recommendation
        table_calc_count = sum(
            1 for ds in self.inventory.data_sources
            for col in ds.columns if col.is_table_calc
        )
        if table_calc_count > 0:
            recs.append(
                f"Found {table_calc_count} table calculations. These require OLAP functions "
                "or SQL window functions in Strategy. Review partitioning/addressing settings."
            )

    # ── Output ────────────────────────────────

    def to_json(self, indent=2) -> str:
        """Serialize the inventory to JSON."""
        return json.dumps(asdict(self.inventory), indent=indent, default=str)

    def to_summary(self) -> str:
        """Generate a human-readable migration summary."""
        inv = self.inventory
        lines = []
        lines.append("=" * 70)
        lines.append("TABLEAU → STRATEGY MIGRATION INVENTORY")
        lines.append("=" * 70)
        lines.append(f"Source File:    {inv.source_file}")
        lines.append(f"Tableau Version: {inv.tableau_version}")
        lines.append(f"Complexity:     {inv.complexity_level} (score: {inv.complexity_score})")
        lines.append("")

        # Data Sources
        lines.append(f"DATA SOURCES ({len(inv.data_sources)})")
        lines.append("-" * 40)
        for ds in inv.data_sources:
            ds_obj = ds if isinstance(ds, DataSourceInfo) else DataSourceInfo(**ds)
            lines.append(f"  • {ds_obj.caption or ds_obj.name}")
            lines.append(f"    Connection: {ds_obj.connection_class}")
            lines.append(f"    Server:     {ds_obj.server}")
            lines.append(f"    Database:   {ds_obj.dbname}")
            tables = ds_obj.tables if isinstance(ds_obj.tables, list) else []
            lines.append(f"    Tables:     {len(tables)}")
            cols = ds_obj.columns if isinstance(ds_obj.columns, list) else []
            calc_cols = [c for c in cols if (c.is_calculated if isinstance(c, ColumnInfo) else c.get('is_calculated', False))]
            lines.append(f"    Columns:    {len(cols)} ({len(calc_cols)} calculated)")
            if ds_obj.is_extract:
                lines.append(f"    ⚠ USES EXTRACT — identify original source")
            if ds_obj.custom_sql:
                lines.append(f"    ⚠ CUSTOM SQL — consider materializing as view")
            lines.append("")

        # Calculated Fields Summary
        all_calcs = []
        for ds in inv.data_sources:
            ds_obj = ds if isinstance(ds, DataSourceInfo) else DataSourceInfo(**ds)
            cols = ds_obj.columns if isinstance(ds_obj.columns, list) else []
            for c in cols:
                col = c if isinstance(c, ColumnInfo) else ColumnInfo(**c)
                if col.is_calculated:
                    all_calcs.append(col)

        if all_calcs:
            lines.append(f"CALCULATED FIELDS ({len(all_calcs)})")
            lines.append("-" * 40)
            lods = [c for c in all_calcs if c.is_lod]
            tcs = [c for c in all_calcs if c.is_table_calc]
            regular = [c for c in all_calcs if not c.is_lod and not c.is_table_calc]

            if lods:
                lines.append(f"  LOD Expressions ({len(lods)}):")
                for c in lods:
                    lines.append(f"    • {c.caption or c.name} [{c.lod_type}]")
                    lines.append(f"      {c.calculation[:80]}{'...' if len(c.calculation) > 80 else ''}")
            if tcs:
                lines.append(f"  Table Calculations ({len(tcs)}):")
                for c in tcs:
                    lines.append(f"    • {c.caption or c.name}")
                    lines.append(f"      {c.calculation[:80]}{'...' if len(c.calculation) > 80 else ''}")
            if regular:
                lines.append(f"  Standard Calculations ({len(regular)}):")
                for c in regular:
                    lines.append(f"    • {c.caption or c.name}: {c.calculation[:60]}{'...' if len(c.calculation) > 60 else ''}")
            lines.append("")

        # Parameters
        if inv.parameters:
            lines.append(f"PARAMETERS ({len(inv.parameters)})")
            lines.append("-" * 40)
            for p in inv.parameters:
                p_obj = p if isinstance(p, ParameterInfo) else ParameterInfo(**p)
                lines.append(f"  • {p_obj.caption or p_obj.name} ({p_obj.datatype})")
                if p_obj.allowable_values == 'list' and p_obj.value_list:
                    lines.append(f"    Values: {', '.join(str(v) for v in p_obj.value_list[:5])}{'...' if len(p_obj.value_list) > 5 else ''}")
                elif p_obj.range_min or p_obj.range_max:
                    lines.append(f"    Range: {p_obj.range_min} → {p_obj.range_max}")
            lines.append("")

        # Worksheets
        lines.append(f"WORKSHEETS ({len(inv.worksheets)})")
        lines.append("-" * 40)
        for ws in inv.worksheets:
            ws_obj = ws if isinstance(ws, WorksheetInfo) else WorksheetInfo(**ws)
            lines.append(f"  • {ws_obj.name}")
            lines.append(f"    Mark Type:    {ws_obj.mark_type} → Strategy: {ws_obj.strategy_viz_type}")
            lines.append(f"    Data Source:  {ws_obj.datasource_caption or ws_obj.datasource}")
            if ws_obj.rows:
                lines.append(f"    Rows:         {', '.join(str(r) for r in ws_obj.rows[:5])}")
            if ws_obj.columns:
                lines.append(f"    Columns:      {', '.join(str(c) for c in ws_obj.columns[:5])}")
            encodings = ws_obj.encodings if isinstance(ws_obj.encodings, list) else []
            if encodings:
                enc_summary = ', '.join(
                    f"{(e.channel if isinstance(e, EncodingInfo) else e.get('channel', ''))}="
                    f"{(e.field if isinstance(e, EncodingInfo) else e.get('field', ''))}"
                    for e in encodings if (e.field if isinstance(e, EncodingInfo) else e.get('field', ''))
                )
                if enc_summary:
                    lines.append(f"    Encodings:    {enc_summary}")
            filters = ws_obj.filters if isinstance(ws_obj.filters, list) else []
            if filters:
                lines.append(f"    Filters:      {len(filters)}")
            lines.append("")

        # Dashboards
        lines.append(f"DASHBOARDS ({len(inv.dashboards)})")
        lines.append("-" * 40)
        for db in inv.dashboards:
            db_obj = db if isinstance(db, DashboardInfo) else DashboardInfo(**db)
            lines.append(f"  • {db_obj.name} ({db_obj.width}x{db_obj.height})")
            zones = db_obj.zones if isinstance(db_obj.zones, list) else []
            viz_zones = [z for z in zones if (z.zone_type if isinstance(z, DashboardZone) else z.get('zone_type', '')) == 'viz']
            filter_zones = [z for z in zones if (z.zone_type if isinstance(z, DashboardZone) else z.get('zone_type', '')) == 'filter']
            lines.append(f"    Viz Panels:   {len(viz_zones)}")
            lines.append(f"    Filter Panels: {len(filter_zones)}")
            actions = db_obj.actions if isinstance(db_obj.actions, list) else []
            if actions:
                lines.append(f"    Actions:      {len(actions)}")
            lines.append("")

        # Recommendations
        if inv.strategy_recommendations:
            lines.append("STRATEGY MIGRATION RECOMMENDATIONS")
            lines.append("-" * 40)
            for i, rec in enumerate(inv.strategy_recommendations, 1):
                lines.append(f"  {i}. {rec}")
            lines.append("")

        # Notes
        if inv.migration_notes:
            lines.append("MIGRATION NOTES")
            lines.append("-" * 40)
            for note in inv.migration_notes:
                lines.append(f"  ⚠ {note}")
            lines.append("")

        return "\n".join(lines)


# ─────────────────────────────────────────────
# CLI Entry Point
# ─────────────────────────────────────────────

def main():
    if len(sys.argv) < 2:
        print("Usage: python tableau_parser.py <path_to_twb_or_twbx> [--output file.json] [--summary]")
        sys.exit(1)

    filepath = sys.argv[1]
    output_file = None
    show_summary = True

    # Parse args
    i = 2
    while i < len(sys.argv):
        if sys.argv[i] == '--output' and i + 1 < len(sys.argv):
            output_file = sys.argv[i + 1]
            i += 2
        elif sys.argv[i] == '--json-only':
            show_summary = False
            i += 1
        else:
            i += 1

    if not os.path.exists(filepath):
        print(f"Error: File not found: {filepath}")
        sys.exit(1)

    # Parse
    parser = TableauParser(filepath)
    inventory = parser.parse()

    # Output summary
    if show_summary:
        print(parser.to_summary())

    # Output JSON
    json_output = parser.to_json()
    if output_file:
        with open(output_file, 'w') as f:
            f.write(json_output)
        print(f"\nJSON inventory written to: {output_file}")
    elif not show_summary:
        print(json_output)


if __name__ == '__main__':
    main()
