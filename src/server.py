import json
import logging
import os

from flask import Flask, jsonify, request
from flask_restx import Resource, fields
from qwc_services_core.api import Api
from qwc_services_core.app import app_nocache
from qwc_services_core.auth import auth_manager, get_identity, optional_auth
from qwc_services_core.runtime_config import RuntimeConfig
from qwc_services_core.tenant_handler import (
    TenantHandler,
    TenantPrefixMiddleware,
    TenantSessionInterface,
)

from pg_search_service import PgClient
from search_geom_service import SearchGeomService
from solr_search_service import SolrClient

# Flask application
app = Flask(__name__)
app_nocache(app)
app.config['RESTX_NO_DEFAULT_ROOT_RULE'] = True
api = Api(
    app,
    version="1.0",
    title="Fulltext Search service API",
    description="""API for QWC Fulltext Search service.

Faceted fulltext search API.

**Structure of search service response:**

    {
      "results": [                             /* Ordered list of result items */
        {
          "feature": {                         /* Feature result item */
            "dataproduct_id": "<string>",      /* Dataproduct identifier, e.g. ch.so.agi.grundbuchplan */
            "id_field_name": "<string>",       /* Feature ID field name */
            "id_field_type": <bool>,           /* True: String type, False: Non-String type */
            "feature_id": "<string>",          /* Value of feature ID column, e.g. 13275442 */
            "display": "<string>",             /* Text to display in search result list */
            "bbox": "<string>",                /* Bounding box of feature geomtry. e.g. [2600000,1200000,2600100,1200100] */
            "srid": "<string>"                 /* The bbox srid */
          }
        },
        {
          "dataproduct": {                     /* Dataproduct result item */
            "type": "<dataproduct_type>",      /* Type of result item: "datasetview", "layergroup", "facadelayer" */
            "stacktype"': "<stacktype>",       /* "foreground" or "background"
            "dataproduct_id": "<string>",      /* Dataproduct identifier, e.g. ch.so.agi.grundbuchplan */
            "display": "<string>",             /* Text to display in search result list */
            "dset_info": "<bool>",             /* Layer description available */
            "sublayers": [                     /* Optional: children of layergroup */
              {
                "dataproduct_id": "<string>",  /* Dataproduct identifier, e.g. ch.so.agi.grundbuchplan */
                "display": "<string>"          /* Display name of layer */
                "dset_info": "<bool>",         /* Layer description available */
              }
            ]
          }
        },
        {...}
      ],
      "result_counts": [
        {
          "dataproduct_id": "<string>",         /* Dataproduct identifier, e.g. ch.so.agi.grundbuchplan */
          "filterword": "<string>",             /* Filter prefix keyword */
          "count": <int>                        /* Number of features */
        },
        {
          "dataproduct_id": "dataproduct",      /* Special key for dataproducts (layers) */
          "filterword": "<string>",             /* Filter prefix keyword */
          "count": <int>                        /* Number of features */
        },
        {...}
      ]
    }
          """,
    default_label="Search operations",
    doc="/api/",
)
app.config.SWAGGER_UI_DOC_EXPANSION = "list"
# disable verbose 404 error message
app.config["ERROR_404_HELP"] = False

auth = auth_manager(app, api)

tenant_handler = TenantHandler(app.logger)
app.wsgi_app = TenantPrefixMiddleware(app.wsgi_app)
app.session_interface = TenantSessionInterface()


def search_handler():
    tenant = tenant_handler.tenant()
    handler = tenant_handler.handler("search", "fts", tenant)
    if handler is None:
        config_handler = RuntimeConfig("search", app.logger, 'qwc-search-service.json')
        config = config_handler.tenant_config(tenant)
        search_backend = config.get("search_backend")
        if search_backend == "pg" or search_backend == "trgm":
            app.logger.debug("Using PG search backend")
            handler = tenant_handler.register_handler("fts", tenant, PgClient(config, tenant, app.logger))
        elif search_backend == "solr":
            app.logger.debug("Using solr search backend")
            handler = tenant_handler.register_handler("fts", tenant, SolrClient(config, tenant, app.logger))
        else:
            app.logger.warn(f"Unknown search backend specified: {config.get('search_backend')}")
    return handler


def search_geom_handler():
    tenant = tenant_handler.tenant()
    handler = tenant_handler.handler("search", "geom", tenant)
    if handler is None:
        handler = tenant_handler.register_handler(
            "geom", tenant, SearchGeomService(tenant, app.logger)
        )
    return handler


@api.route("/fts/", "/", endpoint='root')
class SearchResult(Resource):
    @api.doc("search")
    @api.param("searchtext", "Search string with optional filter prefix")
    @api.param("filter", 'Comma separated list of dataproduct identifiers and keyword "dataproduct"')
    @api.param("limit", "Max number of results")
    @optional_auth
    def get(self):
        """Search for searchtext and return the results"""
        searchtext = request.args.get("searchtext")
        if not searchtext:
            return {"error": "Missing search string"}
        filter_param = request.args.get("filter", "")
        limit = request.args.get("limit", None)
        try:
            if limit:
                limit = int(limit)
                if limit <= 0:
                    limit = None
        except ValueError:
            limit = None

        # split filter and trim whitespace
        filter = [s.strip() for s in filter_param.split(",")]
        # remove empty strings
        filter = [s for s in filter if len(s) > 0]

        handler = search_handler()
        result = handler.search(get_identity(), searchtext, filter, limit)

        return result


@api.route("/geom/<dataset>/")
@api.response(400, "Bad request")
@api.response(404, "Dataset not found or permission error")
@api.param("dataset", 'Identifier of dataset. Example: `"ne_10m_admin_0_countries"`')
class GeomResult(Resource):
    @api.doc("geom")
    @api.param(
        "filter", 'JSON serialized array of filter expressions: `[["attr", "op", "value"], "and/or", ["attr", "op", "value"]]`'
    )
    @optional_auth
    def get(self, dataset):
        """Get dataset geometries

        Return dataset geometries with where clause filters.

        The matching features are returned as GeoJSON FeatureCollection.
        """
        filterexpr = request.args.get("filter")
        handler = search_geom_handler()
        result = handler.query(get_identity(), dataset, filterexpr)
        if "error" not in result:
            return result["feature_collection"]
        else:
            error_code = result.get("error_code") or 404
            api.abort(error_code, result["error"])


""" service info endpoint """
@api.route("/service_info")
class ServiceInfo(Resource):
    def get(self):
        return jsonify({
            "name": "search"
        })

""" schema endpoint """
@api.route("/schema.json")
class ConfigSchema(Resource):
    def get(self):
        with open(RuntimeConfig.schema_path('qwc-search-service.json')) as fh:
            return jsonify(json.load(fh))

""" config validation endpoint """
@api.route("/validate_config")
class ValidateConfig(Resource):
    @api.expect((fields.Raw(), "JSON service config"))
    def post(self):
        handler = RuntimeConfig("search", app.logger, 'qwc-search-service.json')
        config = request.get_json()
        if config is None:
            return jsonify({"errors": "Invalid or missing JSON payload"}), 400

        return jsonify(handler.validate(config))

@app.route("/ready", methods=["GET"])
def ready():
    """readyness probe endpoint"""
    return jsonify({"status": "OK"})


@app.route("/healthz", methods=["GET"])
def healthz():
    """liveness probe endpoint"""
    return jsonify({"status": "OK"})


# local webserver
if __name__ == "__main__":
    print("Starting Search service...")
    app.logger.setLevel(logging.DEBUG)
    app.run(host="localhost", port=os.environ.get("FLASK_RUN_PORT", 5000), debug=True)
