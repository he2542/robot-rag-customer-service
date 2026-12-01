"""Preview or explicitly import administrator-maintained TXT files."""

import argparse
from src.database.schema import init_database
import json

from src.services.corpus import load_internal_files
from src.services.ingestion import KnowledgeBaseService
from src.services.chunking import split_knowledge


def import_knowledge(apply: bool = False) -> int:
    try:
        files = load_internal_files()
        preview = [{"filename": file.filename, "characters": len(file.text),
                    "chunks": len(split_knowledge(file.text, file.filename))} for file in files]
        print(json.dumps({"mode": "apply" if apply else "preview", "files": preview,
                          "total_chunks": sum(item["chunks"] for item in preview)}, ensure_ascii=False))
        if not apply:
            return 0
        service = KnowledgeBaseService()
        for file in files:
            result = service.upload_by_str(file.text, file.filename, internal=True)
            print(json.dumps({"filename": file.filename, "result": result}, ensure_ascii=False))
        return 0
    except Exception as exc:
        # Do not print database URLs, credentials or provider error bodies.
        print(f"导入未完成（{type(exc).__name__}）。请核对资料、模型和数据库配置；已完成文件可断点续跑。")
        return 1



def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="机器人知识库管理")
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import-knowledge", help="预览或导入内部 TXT")
    importer.add_argument("--apply", action="store_true", help="调用嵌入模型并写入已初始化的数据库")
    commands.add_parser("init-db", help="显式初始化业务表，需先启用 pgvector")
    backfill = commands.add_parser("backfill-metadata", help="预览当前版本元数据回填")
    backfill.add_argument("--apply", action="store_true", help="仅更新元数据，不调用模型")
    sparse = commands.add_parser("backfill-sparse-index", help="预览全文索引回填（全部存量切片）")
    sparse.add_argument("--apply", action="store_true", help="仅更新全文索引，不调用模型")
    args = parser.parse_args(argv)
    if args.command == "backfill-sparse-index":
        from src.crud.knowledge import backfill_sparse_index
        try:
            print(json.dumps(backfill_sparse_index(apply=args.apply), ensure_ascii=False))
            return 0
        except Exception as exc:
            print(f"稀疏索引回填失败（{type(exc).__name__}），请先执行 init-db 并核对数据库配置。")
            return 1
    if args.command == "import-knowledge":
        return import_knowledge(args.apply)
    if args.command == "backfill-metadata":
        from src.services.metadata import backfill_metadata
        try:
            print(json.dumps(backfill_metadata(apply=args.apply), ensure_ascii=False))
            return 0
        except Exception as exc:
            print(f"回填失败（{type(exc).__name__}），请核对数据库与资料配置。")
            return 1
    try:
        init_database()
    except Exception as exc:
        print(f"初始化未完成（{type(exc).__name__}），请核对数据库配置与扩展。")
        return 1
    print("PostgreSQL vector schema ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
