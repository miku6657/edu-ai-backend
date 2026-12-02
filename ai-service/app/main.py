import hmac
import logging
import pymupdf
import time
from contextlib import asynccontextmanager
from threading import Lock

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from .chat_service import create_chat_client
from .config import AI_INTERNAL_KEY, PDF_STORAGE_DIR
from .document_summary_service import generate_document_summary
from .exercise_recommendation_service import recommend_exercises
from .embedding_migration import migrate_course
from .embedding_service import create_embedding_client, embed_texts
from .pdf_merger import merge_pdf_files
from .pdf_parser import parse_pdf
from .rag_service import rag_stream
from .vector_store import (
    cleanup_orphan_migration_collections,
    delete_document_vectors_all_versions,
    get_or_create_index_collection,
    index_document_into_collection,
    read_document_chunks,
)

logger = logging.getLogger(__name__)

# 单进程索引锁
index_lock = Lock()


def require_internal(
    x_internal_key: str = Header(alias="X-Internal-Key"),
) -> None:
    """校验内部认证密钥，只允许 Java 后端调用 /internal 接口。"""
    if not hmac.compare_digest(x_internal_key, AI_INTERNAL_KEY):
        raise HTTPException(status_code=401, detail="无效的内部认证密钥")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("edu05-ai-service 启动")
    yield
    logger.info("edu05-ai-service 关闭")


app = FastAPI(title="edu05-ai-service", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
):
    logger.warning(
        "请求参数校验失败: path=%s, errors=%s",
        request.url.path,
        [
            {
                "loc": item.get("loc"),
                "type": item.get("type"),
                "msg": item.get("msg"),
            }
            for item in exc.errors()
        ],
    )
    return await request_validation_exception_handler(
        request,
        exc,
    )


class IndexRequest(BaseModel):
    course_id: int = Field(gt=0)
    document_id: int = Field(gt=0)
    storage_name: str = Field(
        min_length=1,
        max_length=100,
    )
    chunking_version: int = Field(
        default=1,
        ge=1,
        le=3,
    )
    embedding_version: int = Field(
        default=1,
        ge=1,
    )
    collection_name: str = Field(
        min_length=1,
        max_length=63,
    )
    embedding_model: str = Field(
        min_length=1,
        max_length=100,
    )
    embedding_base_url: str = Field(
        min_length=1,
        max_length=500,
    )
    embedding_api_key: str = Field(
        default="",
        max_length=1000,
    )
    expected_dimension: int = Field(
        gt=0,
        le=8192,
    )


class PdfQualityInspectRequest(BaseModel):
    storage_name: str = Field(
        min_length=1,
        max_length=100,
    )


class SummaryChunk(BaseModel):
    page: int = Field(
        ge=1,
        le=10000,
    )
    chunk_index: int = Field(
        ge=0,
    )
    section_title: str | None = Field(
        default=None,
        max_length=500,
    )
    text: str = Field(
        min_length=1,
        max_length=6000,
    )


class DocumentSummaryRequest(BaseModel):
    document_title: str = Field(
        min_length=1,
        max_length=255,
    )
    model: str = Field(
        min_length=1,
        max_length=100,
    )
    api_key: str = Field(
        default="",
        max_length=1000,
    )
    base_url: str = Field(
        min_length=1,
        max_length=500,
    )
    chunks: list[SummaryChunk] = Field(
        min_length=1,
        max_length=2000,
    )


class ExerciseRecommendationKnowledgePoint(BaseModel):

    knowledgePointId: str

    title: str = Field(
        min_length=1,
        max_length=500,
    )

    masteryRate: int | None = Field(
        default=None,
        ge=0,
        le=100,
    )

    masteryStatus: str

    targetDifficulty: int = Field(
        ge=1,
        le=3,
    )


class ExerciseRecommendationCandidate(BaseModel):

    exerciseId: str

    courseId: str

    courseName: str = Field(
        max_length=200,
    )

    title: str = Field(
        min_length=1,
        max_length=500,
    )

    difficulty: int = Field(
        ge=1,
        le=3,
    )

    estimatedMinutes: int = Field(
        ge=0,
    )

    questionCount: int = Field(
        ge=0,
    )

    relevanceScore: int

    matchedKnowledgePoints: list[
        ExerciseRecommendationKnowledgePoint
    ] = Field(
        min_length=1,
        max_length=10,
    )


class ExerciseRecommendationRequest(BaseModel):

    model: str = Field(
        min_length=1,
        max_length=100,
    )

    api_key: str = Field(
        default="",
        max_length=1000,
    )

    base_url: str = Field(
        min_length=1,
        max_length=500,
    )

    max_recommendations: int = Field(
        default=8,
        ge=1,
        le=8,
    )

    candidates: list[
        ExerciseRecommendationCandidate
    ] = Field(
        min_length=1,
        max_length=20,
    )


class MergePdfRequest(BaseModel):
    storage_names: list[str] = Field(
        min_length=2,
        max_length=10,
    )


class HistoryMessage(BaseModel):
    role: str
    content: str = Field(
        min_length=1,
        max_length=10000,
    )


class ChatRequest(BaseModel):
    course_id: int = Field(gt=0)
    allowed_document_ids: list[str]
    question: str = Field(
        min_length=1,
        max_length=2000,
    )
    history: list[HistoryMessage] = Field(
        default_factory=list,
        max_length=10,
    )
    embedding_version: int = Field(ge=1)
    collection_name: str = Field(
        min_length=1,
        max_length=63,
    )
    embedding_dimension: int = Field(
        gt=0,
        le=8192,
    )
    chat_model: str = Field(
        min_length=1,
        max_length=100,
    )
    chat_api_key: str = Field(
        default="",
        max_length=1000,
    )
    chat_base_url: str = Field(
        min_length=1,
        max_length=500,
    )
    embedding_model: str = Field(
        min_length=1,
        max_length=100,
    )
    embedding_api_key: str = Field(
        default="",
        max_length=1000,
    )
    embedding_base_url: str = Field(
        min_length=1,
        max_length=500,
    )


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post(
    "/internal/documents/summary/generate",
    dependencies=[Depends(require_internal)],
)
def internal_generate_document_summary(
    request: DocumentSummaryRequest,
):
    total_chars = sum(
        len(item.text)
        for item in request.chunks
    )
    if total_chars > 1_000_000:
        raise HTTPException(
            status_code=413,
            detail=(
                "资料正文超过1000000字符的单次处理上限，"
                "请拆分资料或分册上传"
            ),
        )
    chunks = [
        {
            "page": item.page,
            "chunk_index": item.chunk_index,
            "section_title": item.section_title,
            "text": item.text,
        }
        for item in request.chunks
    ]
    try:
        result = generate_document_summary(
            document_title=request.document_title,
            chunks=chunks,
            model=request.model,
            api_key=request.api_key,
            base_url=request.base_url,
        )
        return result
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )
    except Exception as exc:
        logger.error(
            "文档摘要生成失败，model=%s，error_type=%s",
            request.model,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="AI摘要生成失败，请检查模型配置或稍后重试",
        )


@app.post(
    "/internal/exercises/recommend",
    dependencies=[Depends(require_internal)],
)
def internal_recommend_exercises(
    request: ExerciseRecommendationRequest,
):
    try:
        result = recommend_exercises(
            candidates=[
                candidate.model_dump()
                for candidate in request.candidates
            ],
            model=request.model,
            api_key=request.api_key,
            base_url=request.base_url,
            max_recommendations=request.max_recommendations,
        )
        logger.info(
            "AI练习推荐完成，候选数量=%s，推荐数量=%s",
            len(request.candidates),
            len(result["recommendations"]),
        )
        return result
    except ValueError as exc:
        logger.warning(
            "AI练习推荐结果校验失败，error_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )
    except Exception as exc:
        logger.error(
            "AI练习推荐失败，model=%s，error_type=%s",
            request.model,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="AI练习推荐失败，请检查模型配置或稍后重试",
        )


class ModelProbeRequest(BaseModel):
    probe_type: str = Field(min_length=1, max_length=20)
    provider: str = Field(min_length=1, max_length=40)
    base_url: str = Field(min_length=1, max_length=500)
    api_key: str = Field(default="", max_length=1000)
    model_name: str = Field(min_length=1, max_length=100)


@app.post(
    "/internal/model/probe",
    dependencies=[Depends(require_internal)],
)
def internal_model_probe(request: ModelProbeRequest):
    started = time.perf_counter()

    try:
        if request.probe_type == "CHAT":
            client = create_chat_client(
                api_key=request.api_key,
                base_url=request.base_url,
            )
            client.chat.completions.create(
                model=request.model_name,
                messages=[{"role": "user", "content": "请回复OK"}],
                max_tokens=16,
            )
            actual_dim = None

        elif request.probe_type == "EMBEDDING":
            client = create_embedding_client(
                api_key=request.api_key,
                base_url=request.base_url,
            )
            response = client.embeddings.create(
                model=request.model_name,
                input=["模型连通性测试"],
            )
            actual_dim = len(response.data[0].embedding)

        else:
            raise HTTPException(
                status_code=400,
                detail="不支持的探测类型，仅支持 CHAT / EMBEDDING",
            )

    except HTTPException:
        raise

    except Exception as exc:
        logger.warning(
            "模型探测失败: type=%s model=%s err=%s",
            request.probe_type,
            request.model_name,
            exc,
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        return {
            "reachable": False,
            "probe_type": request.probe_type,
            "model_name": request.model_name,
            "actual_dim": None,
            "latency_ms": latency_ms,
            "error": str(exc),
        }

    latency_ms = int((time.perf_counter() - started) * 1000)
    return {
        "reachable": True,
        "probe_type": request.probe_type,
        "model_name": request.model_name,
        "actual_dim": actual_dim,
        "latency_ms": latency_ms,
    }


@app.post("/internal/index")
def internal_index(req: IndexRequest, _: None = Depends(require_internal)):
    pdf_path = (PDF_STORAGE_DIR / req.storage_name).resolve()

    # 防止路径穿越
    if not pdf_path.is_relative_to(PDF_STORAGE_DIR.resolve()):
        raise HTTPException(status_code=400, detail="非法文件名")

    if not pdf_path.is_file():
        raise HTTPException(status_code=404, detail="PDF 文件不存在")

    try:
        chunks = parse_pdf(
            pdf_path,
            chunking_version=req.chunking_version,
        )
        if not chunks:
            raise ValueError("未从 PDF 提取到文本")

        embedding_client = create_embedding_client(
            api_key=req.embedding_api_key,
            base_url=req.embedding_base_url,
        )

        collection = get_or_create_index_collection(req.collection_name)

        # 维度校验：取第一个切片作为样本。
        sample = embed_texts(
            [chunks[0]["text"]],
            model=req.embedding_model,
            client=embedding_client,
        )
        if len(sample[0]) != req.expected_dimension:
            raise ValueError(
                f"Embedding维度不匹配: 期望{req.expected_dimension}, "
                f"实际{len(sample[0])}"
            )

        indexed = index_document_into_collection(
            collection,
            req.document_id,
            chunks,
            model=req.embedding_model,
            embedding_client=embedding_client,
            active="1",
        )

    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {
        "document_id": req.document_id,
        "chunking_version": req.chunking_version,
        "indexed_chunks": indexed,
        "chunks": chunks,
    }


@app.post(
    "/internal/documents/quality/inspect",
    dependencies=[Depends(require_internal)],
)
def internal_pdf_quality_inspect(
    request: PdfQualityInspectRequest,
):
    pdf_path = (PDF_STORAGE_DIR / request.storage_name).resolve()

    if not pdf_path.is_relative_to(PDF_STORAGE_DIR.resolve()):
        raise HTTPException(
            status_code=400,
            detail="非法文件名",
        )

    if not pdf_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="PDF文件不存在",
        )

    try:
        pages_without_text = []
        image_only_pages = []
        parse_error_pages = []

        with pymupdf.open(pdf_path) as document:
            page_count = document.page_count

            if page_count <= 0:
                raise ValueError("PDF没有有效页面")

            for index, page in enumerate(
                document,
                start=1,
            ):
                try:
                    page_text = (
                        page.get_text("text") or ""
                    ).strip()
                    images = page.get_images(full=True)

                    if not page_text:
                        pages_without_text.append(index)
                        if images:
                            image_only_pages.append(index)
                except Exception:
                    parse_error_pages.append(index)

        return {
            "page_count": page_count,
            "pages_without_text": pages_without_text,
            "image_only_pages": image_only_pages,
            "parse_error_pages": parse_error_pages,
        }

    except HTTPException:
        raise

    except Exception as exc:
        logger.exception(
            "PDF质量检查失败，storage_name=%s",
            request.storage_name,
        )
        raise HTTPException(
            status_code=400,
            detail="PDF无法正常读取，质量检查失败",
        ) from exc


@app.post(
    "/internal/chat/stream",
    dependencies=[Depends(require_internal)],
)
def chat_stream_api(request: ChatRequest):
    history = [
        {
            "role": item.role,
            "content": item.content,
        }
        for item in request.history
        if item.role in ("user", "assistant")
    ]

    return StreamingResponse(
        rag_stream(
            course_id=request.course_id,
            question=request.question.strip(),
            history=history,
            allowed_document_ids=request.allowed_document_ids,
            embedding_version=request.embedding_version,
            collection_name_value=request.collection_name,
            chat_model=request.chat_model,
            chat_api_key=request.chat_api_key,
            chat_base_url=request.chat_base_url,
            embedding_model=request.embedding_model,
            embedding_api_key=request.embedding_api_key,
            embedding_base_url=request.embedding_base_url,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


class MigrationDocument(BaseModel):
    document_id: int = Field(gt=0)
    storage_name: str = Field(
        min_length=1,
        max_length=100,
    )
    chunking_version: int = Field(
        default=1,
        ge=1,
        le=3,
    )


class CourseMigrationRequest(BaseModel):
    migration_id: int = Field(gt=0)
    execution_token: str = Field(
        min_length=1,
        max_length=128,
    )
    course_id: int = Field(gt=0)
    source_version: int = Field(ge=1)
    target_version: int = Field(ge=2)
    source_collection_name: str = Field(
        min_length=1,
        max_length=63,
    )
    documents: list[MigrationDocument] = Field(
        min_length=1,
        max_length=500,
    )
    provider: str = Field(min_length=1, max_length=40)
    base_url: str = Field(min_length=1, max_length=500)
    api_key: str = Field(default="", max_length=1000)
    model: str = Field(min_length=1, max_length=100)
    expected_dimension: int = Field(gt=0, le=8192)


@app.post(
    "/internal/embedding/migrate",
    dependencies=[Depends(require_internal)],
)
def internal_embedding_migrate(
    request: CourseMigrationRequest,
):
    documents = [
        item.model_dump()
        for item in request.documents
    ]
    try:
        result = migrate_course(
            migration_id=request.migration_id,
            execution_token=request.execution_token,
            course_id=request.course_id,
            source_version=request.source_version,
            target_version=request.target_version,
            source_collection_name=request.source_collection_name,
            documents=documents,
            pdf_storage_dir=PDF_STORAGE_DIR,
            provider=request.provider,
            base_url=request.base_url,
            api_key=request.api_key,
            model=request.model,
            expected_dimension=request.expected_dimension,
        )
        return result
    except Exception:
        logger.exception(
            "Embedding migration failed: course_id=%s",
            request.course_id,
        )
        raise HTTPException(
            status_code=500,
            detail="Embedding迁移失败",
        )


class DeleteDocumentRequest(BaseModel):
    course_id: int = Field(gt=0)
    document_id: int = Field(gt=0)


@app.post(
    "/internal/documents/delete",
    dependencies=[Depends(require_internal)],
)
def delete_document_api(request: DeleteDocumentRequest):
    try:
        # 与 PDF 索引使用同一把锁，避免进程内读写冲突
        with index_lock:
            deleted_count = delete_document_vectors_all_versions(
                course_id=request.course_id,
                document_id=request.document_id,
            )
        return {
            "success": True,
            "document_id": request.document_id,
            "deleted_vectors": deleted_count,
        }
    except Exception as error:
        logger.exception(
            "Delete vectors failed: document_id=%s",
            request.document_id,
        )
        raise HTTPException(
            status_code=500,
            detail="删除向量失败",
        )


class CleanupRequest(BaseModel):
    keep_collection_names: list[str] = Field(default_factory=list)
    min_age_hours: int = Field(default=48, gt=0)


@app.post(
    "/internal/embedding/collections/cleanup",
    dependencies=[Depends(require_internal)],
)
def internal_cleanup_collections(request: CleanupRequest):
    try:
        with index_lock:
            result = cleanup_orphan_migration_collections(
                keep_collection_names=request.keep_collection_names,
                min_age_hours=request.min_age_hours,
            )
        return result
    except Exception:
        logger.exception("Collection cleanup failed")
        raise HTTPException(
            status_code=500,
            detail="Collection清理失败",
        )


@app.post(
    "/internal/documents/merge",
    dependencies=[Depends(require_internal)],
)
def internal_merge_pdf(
    request: MergePdfRequest,
):
    try:
        pdf_data = merge_pdf_files(
            request.storage_names
        )
        return Response(
            content=pdf_data,
            media_type="application/pdf",
            headers={
                "Cache-Control": "no-store",
            },
        )
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(
            status_code=400,
            detail=str(error),
        ) from error
    except Exception as error:
        logger.exception("课程PDF合并失败")
        raise HTTPException(
            status_code=500,
            detail="PDF合并失败",
        )


class ReadDocumentChunksRequest(BaseModel):
    course_id: int = Field(gt=0)
    document_id: int = Field(gt=0)
    collection_name: str = Field(
        min_length=1,
        max_length=63,
    )
    chunking_version: int = Field(
        default=1,
        ge=1,
        le=3,
    )


@app.post(
    "/internal/documents/chunks",
    dependencies=[Depends(require_internal)],
)
def internal_read_document_chunks(
    request: ReadDocumentChunksRequest,
    _: None = Depends(require_internal),
):
    try:
        chunks = read_document_chunks(
            collection_name_value=(
                request.collection_name
            ),
            course_id=request.course_id,
            document_id=request.document_id,
        )
        if not chunks:
            raise HTTPException(
                status_code=404,
                detail="当前知识库没有可补录的文档切片",
            )

        return {
            "document_id": request.document_id,
            "chunking_version": request.chunking_version,
            "indexed_chunks": len(chunks),
            "chunks": chunks,
        }

    except HTTPException:
        raise
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )
    except Exception:
        logger.exception("读取文档切片失败")
        raise HTTPException(
            status_code=500,
            detail="读取文档切片失败",
        )
