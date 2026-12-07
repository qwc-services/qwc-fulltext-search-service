import re
from uuid import UUID

from flask import json
from qwc_services_core.database import DatabaseEngine
from qwc_services_core.permissions_reader import PermissionsReader
from qwc_services_core.runtime_config import RuntimeConfig
from sqlalchemy.sql import text as sql_text

from search_resources import SearchResources

# Extract coords from bbox string like
# BOX(2644230.6300308 1246806.79350726,2644465.86084414 1246867.82022007)
BBOX_RE = re.compile(r"^BOX\((-?\d+(\.\d+)?) (-?\d+(\.\d+)?),(-?\d+(\.\d+)?) (-?\d+(\.\d+)?)\)$")


class SearchGeomService:
    """SearchGeomService class

    Subset of Data Service for getting feature geometries.
    """

    def __init__(self, tenant, logger):
        """Constructor

        :param Logger logger: Application logger
        """
        self.logger = logger

        config_handler = RuntimeConfig("search", logger, 'qwc-search-service.json')
        config = config_handler.tenant_config(tenant)
        permissions = PermissionsReader(tenant, logger)
        self.resources = SearchResources(config, permissions)

        self.db_engine = DatabaseEngine()
        self.dbs = {}  # db connections with db_url as key
        self.default_db_url = config.get("db_url")

    def _get_db(self, cfg):
        db_url = cfg.get("db_url", self.default_db_url)
        if db_url not in self.dbs:
            self.dbs[db_url] = self.db_engine.db_engine(db_url)
        return self.dbs[db_url]

    def query(self, identity, dataset, filterexpr):
        """Find dataset features inside bounding box.

        :param str identity: User name or Identity dict
        :param str dataset: Dataset ID
        :param str filterexpr: JSON serialized array of filter expressions: [["<attr>", "=", "<value>"]]
        """
        solr_facets = self.resources.solr_facets(identity)
        resource_cfg = solr_facets.get(dataset)

        if filterexpr is None:
            return {
                "error": "Empty filter expression",
                "error_code": 400,
            }

        if resource_cfg is not None:
            # Column for feature ID. If unset, field from filterexpr is used
            self.primary_key = resource_cfg.get("search_id_col")
            # parse and validate input filter
            filterexpr = self._parse_filter(filterexpr)
            if filterexpr[0] is None:
                return {
                    "error": "Invalid filter expression: " + filterexpr[1],
                    "error_code": 400,
                }
            facet_column = resource_cfg.get("facet_column")
            # Append dataset where clause for search view
            if facet_column:
                sql = " AND ".join([filterexpr[0], f'"{facet_column}"=:vs'])
                filterexpr[1]["vs"] = dataset
                filterexpr = (sql, filterexpr[1])

            feature_collection = self._index(filterexpr, resource_cfg)
            return {"feature_collection": feature_collection}
        else:
            self.logger.debug(f"No available/permitted facet configuration for {dataset}")
            return {"error": "Dataset not found or permission error"}

    def _index(self, filterexpr, cfg):
        """Find features by filter query.

        :param (sql, params) filterexpr: A filter expression as a tuple (sql_expr, bind_params)
        """
        db = self._get_db(cfg)
        table_name = cfg.get("table_name", "search_v")
        geometry_column = cfg.get("geometry_column", "geom")

        # build query SQL

        # select id
        columns = ", ".join([f'"{self.primary_key}"'])
        quoted_table = ".".join(f'"{s}"' for s in table_name.split("."))

        where_clauses = []
        params = {}

        if filterexpr is not None:
            where_clauses.append(filterexpr[0])
            params.update(filterexpr[1])

        where_clause = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        sql = sql_text(f"""
            SELECT {columns},
                ST_AsGeoJSON(ST_CurveToLine("{geometry_column}")) AS json_geom,
                ST_Srid("{geometry_column}") AS srid,
                ST_Extent("{geometry_column}") OVER () AS bbox_
            FROM {quoted_table}
            {where_clause}
        """)
        self.logger.debug(f"index query: {sql}")
        self.logger.debug(f"params: {params}")

        # connect to database and start transaction (for read-only access)
        conn = db.connect()
        trans = conn.begin()

        # execute query
        features = []
        result = conn.execute(sql, params).mappings()

        srid = 4326
        bbox = None
        for row in result:
            # NOTE: feature CRS removed by marshalling
            features.append(self._feature_from_query(row))
            srid = row["srid"]
            bbox = row["bbox_"]

        if bbox:
            m = BBOX_RE.match(bbox)
            # xmin, ymin, xmax, ymax
            bbox = [
                float(m.group(1)),
                float(m.group(3)),
                float(m.group(5)),
                float(m.group(7)),
            ]

        # roll back transaction and close database connection
        trans.rollback()
        conn.close()

        return {
            "type": "FeatureCollection",
            "crs": {
                "type": "name",
                "properties": {
                    # NOTE: return CRS name as EPSG:xxxx and not as OGC URN
                    #       to work with QWC2 dataset search
                    "name": f"EPSG:{srid}"
                    # 'name': 'urn:ogc:def:crs:EPSG::%d' % srid
                },
            },
            "features": features,
            "bbox": bbox,
        }

    def _parse_filter(self, filterstr):
        """Parse and validate a filter expression and return a tuple (sql_expr, bind_params).

        :param str filterstr: JSON serialized array of filter expressions: [["<attr>", "=", "<value>"]]
        """
        filterarray = json.loads(filterstr)

        sql = []
        params = {}
        if type(filterarray) is not list or len(filterarray) != 1:
            return (None, "Invalid filter expression")
        i = 0
        expr = filterarray[i]
        if type(expr) is not list or len(expr) != 3:
            # Filter expr must have exactly three parts
            return (None, "Incorrect number of entries in filter expression")
        column_name = expr[0]
        if type(column_name) is not str:
            return (None, "Invalid column name")
        if self.primary_key is None:
            self.primary_key = column_name

        op = expr[1].upper().strip()
        if type(expr[1]) is not str or op not in ["="]:
            return (None, "Invalid operator")

        value = expr[2]
        if type(value) not in [int, float, str]:
            return (None, "Invalid value")

        sql.append(f'"{column_name}" {op} :v{i}')

        params[f"v{i}"] = value

        if not sql:
            return (None, "Empty expression")
        else:
            return (f'({" ".join(sql)})', params)

    def _feature_from_query(self, row):
        """Build GeoJSON Feature from query result row.

        :param obj row: Row result from query
        """
        pk = row[self.primary_key]
        # Ensure UUID primary key is JSON serializable
        if isinstance(pk, UUID):
            pk = str(pk)

        return {
            "type": "Feature",
            "id": pk,
            "geometry": json.loads(row["json_geom"] or "null"),
            "properties": {},
        }
