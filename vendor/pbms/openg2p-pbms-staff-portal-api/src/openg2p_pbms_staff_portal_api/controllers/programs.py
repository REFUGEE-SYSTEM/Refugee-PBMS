import logging
import os

import psycopg
from openg2p_fastapi_common.controller import BaseController

from ..config import Settings

_config = Settings.get_config()
_logger = logging.getLogger(_config.logging_default_logger_name)


class ProgramController(BaseController):
    """Read-only endpoint exposing active PBMS programs for Registry codelist sync."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.router.tags += ["PBMS Programs"]
        self.router.add_api_route(
            "/programs",
            self.get_programs,
            methods=["GET"],
        )

    async def get_programs(self) -> dict:
        conn = await psycopg.AsyncConnection.connect(
            host=os.getenv("STAFF_PORTAL_API_DB_HOSTNAME_PBMS", "postgres"),
            port=int(os.getenv("STAFF_PORTAL_API_DB_PORT_PBMS", "5432")),
            dbname=os.getenv("STAFF_PORTAL_API_DB_DBNAME_PBMS", "pbmsdb"),
            user=os.getenv("STAFF_PORTAL_API_DB_USERNAME_PBMS", "pbmsuser"),
            password=os.getenv("STAFF_PORTAL_API_DB_PASSWORD_PBMS", ""),
        )
        async with conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT id, program_mnemonic, create_date, write_date, program_status
                    FROM g2p_program_definition
                    WHERE COALESCE(active, true) = true
                      AND COALESCE(TRIM(program_mnemonic), '') <> ''
                    ORDER BY id ASC
                    """
                )
                rows = await cur.fetchall()

        return {
            "programs": [
                {
                    "value_id": f"PBMS_{prog_id}",
                    "program_mnemonic": mnemonic.strip(),
                    "sort_order": idx,
                    "create_date": create_dt.date().isoformat() if create_dt else None,
                    "closing_date": (
                        write_dt.date().isoformat()
                        if (status or "").strip().upper() in ("CLOSED", "COMPLETED") and write_dt
                        else None
                    ),
                    "program_status": status or "ACTIVE",
                }
                for idx, (prog_id, mnemonic, create_dt, write_dt, status) in enumerate(rows, start=1)
            ]
        }
