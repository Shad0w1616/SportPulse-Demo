import argparse
import json
import sys
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from app.catalog_import.schema import ReviewInput
from app.catalog_import.service import CatalogImporter, ImportError
from app.core.config import Settings


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Stage and apply local synthetic catalog fixtures"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("stage").add_argument("file", type=Path)
    commands.add_parser("preview").add_argument("snapshot_id", type=int)
    review = commands.add_parser("review")
    review.add_argument("snapshot_id", type=int)
    review.add_argument("file", type=Path)
    apply = commands.add_parser("apply")
    apply.add_argument("snapshot_id", type=int)
    apply.add_argument("--preview-id", type=int, required=True)
    commands.add_parser("rollback").add_argument("apply_id", type=int)
    args = parser.parse_args()

    settings = Settings()
    engine = create_engine(
        settings.database_url, connect_args={"connect_timeout": 3}, hide_parameters=True
    )
    try:
        importer = CatalogImporter(engine, settings.app_env)
        match args.command:
            case "stage":
                result = importer.stage(args.file.read_bytes())
            case "preview":
                result = importer.preview(args.snapshot_id)
            case "review":
                decisions = ReviewInput.model_validate_json(args.file.read_bytes())
                result = importer.review(args.snapshot_id, decisions)
            case "apply":
                result = importer.apply(args.snapshot_id, args.preview_id)
            case "rollback":
                result = importer.rollback(args.apply_id)
    except ImportError as error:
        return fail(error.code, str(error))
    except ValidationError as error:
        return fail(
            "INVALID_INPUT", error.errors(include_input=False, include_context=False)
        )
    except OSError as error:
        return fail("FILE_ERROR", error.strerror or "Cannot read the input file")
    except SQLAlchemyError:
        return fail("DATABASE_ERROR", "Check the local database and migration status")
    finally:
        engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def fail(code: str, detail: str | list) -> int:
    print(
        json.dumps({"code": code, "detail": detail}, ensure_ascii=False),
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
