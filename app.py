from google import genai
from google.genai.types import Tool, GenerateContentConfig, Part, ToolConfig, FunctionCallingConfig, AutomaticFunctionCallingConfig

import mimetypes, json, os, time, uuid, asyncio
from typing import List, Optional, Any, Dict, AsyncGenerator
from pydantic import ValidationError

from fastapi import FastAPI, UploadFile, File, Form, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse, StreamingResponse
import traceback
import subprocess
import tempfile
import pypandoc

try:
    pypandoc.get_pandoc_version()
except OSError:
    print("Pandoc not found - downloading...")
    pypandoc.download_pandoc()

from model.k12_model import K12
from model.kindergarten_model import Kindergarten
from model.create_doc_model import DocCreate
from doc_utils import gen_doc
from utils import convert_k12, convert_kindergarten, validate_k12, validate_kindergarten, has_valid_key, parse_json, has_valid_tool, parse_json_tool
from service import generate_lessonplan, generate_lessonplan_custom
from html_utils import convert_k12_objectives, convert_k12_resources, convert_k12_activities, convert_kindergarten_objectives, convert_kindergarten_resources, convert_kindergarten_activities, gen_html


API_KEY = ""
client = genai.Client(api_key=API_KEY)

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DOWNLOAD_STORE: Dict[str, str] = {}

SUPPORTED_MIME_TYPES = [
    "application/pdf",
    "audio/mpeg",
    "audio/mp3",
    "audio/wav",
    "image/png",
    "image/jpeg",
    "image/webp",
    "text/plain",
    "video/mov",
    "video/mpeg",
    "video/mp4",
    "video/mpg",
    "video/avi",
    "video/wmv",
    "video/mpegps",
    "video/flv",
]

async def docx_to_md(file_path):
    try:
        md_text = pypandoc.convert_file(file_path, "md")
        return Part.from_bytes(data=md_text.encode("utf-8"), mime_type="text/markdown")
    except Exception as e:
        print(f"[WARN] Pandoc convert fail for {file_path}: {e}")
        return None
    
async def doc_to_md(file_path):
    outdir = os.path.dirname(file_path) or "."
    try:
        subprocess.run(
            [
                "libreoffice",
                "--headless",
                "--norestore",
                "--nolockcheck",
                "--nofirststartwizard",
                "--convert-to", "docx",
                "--outdir", outdir,
                file_path,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        base, _ = os.path.splitext(file_path)
        docx_path = base + ".docx"
        return await docx_to_md(docx_path)
    except Exception as e:
        print(f"[ERROR] convert_doc_to_docx fail for {file_path}: {e}")
        return None


async def process_file(f):
    try:
        mime = f.content_type or "application/octet-stream"
        data = await f.read()

        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(f.filename)[1]) as tmp:
            tmp.write(data)
            tmp_path = tmp.name

        if mime in SUPPORTED_MIME_TYPES:
            return Part.from_bytes(data=data, mime_type=mime)
        else:
            if mime == "application/msword" or tmp_path.endswith(".doc"):
                return await doc_to_md(tmp_path)
            
            if mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
                return await docx_to_md(tmp_path)
            else:
                print(f"[WARN] Unsupported mime type {mime} for {f.filename}")
                return None
    except Exception as e:
        print(f"[ERROR] Fail to process {getattr(f, 'filename', 'unknown')}: {e}")
        return None

@app.post("/api/k12")
async def generate_k12(
    prompt: str = Form(..., description="Instruction or prompt for the generator"),
    files: Optional[List[UploadFile]] = File(default=None, description="Optional files to include")
):
    try:
        SYS_MSG = """
            You are an expert lesson plan generator. Your task is to generate structured lesson plans based on user requirements, strictly following the specified JSON schema with markdown content.

            # User Instruction: {instruction}

            # Tone: formal, clear, structured

            - All content must be in plain text. Do not use any markdown formatting such as bold, italic, headings, lists, or other special symbols.
            - All text content must be in Vietnamese.
            - All lesson plans must follow the correct logical flow for a typical teaching period in Vietnam.
            - For each activity, clearly describe actions of both Teacher (Giáo viên) and Student (Học sinh).
            - Focus on clear, measurable objectives and expected learning outcomes.
            - Make sure that the lesson plan is pedagogically sound, well-structured, and matches the educational context of Vietnam's K-12 education system.
            - All generated Vietnamese text must use correct spelling, grammar, and punctuation.
            - If quotation marks are used, always format them using Word's typographic quotation marks (“ ”)
            - Do not include images or external URLs.
            - User instrction should always be followed and should supercede any other instruction.
            - Output must be a valid JSON object strictly following the LessonPlan schema.
        """
        response_format = K12.model_json_schema()
        system_prompt = SYS_MSG.format(instruction=prompt)
        contents = [prompt]
        for f in files:
            part = await process_file(f)
            if part:
                print(f"[INFO] Processed file {f.filename}")
                contents.append(part)
        
        error_msg = None
        for attempt in range(3):
            response = generate_lessonplan(contents, system_prompt, response_format)
            response_json = json.loads(response)
            try:
                validate = validate_k12(response_json)
                with open("out_k12.txt", "w", encoding="utf-8") as f:
                    f.write(response)
                output_path = convert_k12(response_json)
                if output_path:
                    return FileResponse(
                        path=output_path,
                        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        filename="giao_an.docx"
                    )
                else:
                    return JSONResponse(
                        status_code=500,
                        content={"error": "Đã xảy ra lỗi khi tạo file docx."}
                    )
            except ValidationError as e:
                error_msg = str(e.errors())
                print(f"Attempt #{attempt+1}: Error")

        if error_msg:
            return JSONResponse(
                status_code=500,
                content={"error": "Đã xảy ra lỗi khi tạo giáo án.", "details": str(error_msg)}
            )

    except Exception as e:
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"error": "Đã xảy ra lỗi trong quá trình xử lý.", "details": str(e)}
        )
    
@app.post("/api/kindergarten")
async def generate_kindergarten(
    prompt: str = Form(..., description="Instruction or prompt for the generator"),
    files: Optional[List[UploadFile]] = File(default=None, description="Optional files to include")
):
    try:
        SYS_MSG = """
            You are an expert kindergarten lesson plan generator specialized in Vietnam's STEM-5E education framework. Your task is to generate structured kindergarten lesson plans based on user requirements, strictly following the specified JSON schema with markdown content.

            # User Instruction: {instruction}

            # Tone: formal, clear, structured

            - All text must be written in plain text without any Markdown formatting such as bold, italics, headings, lists, or special symbols.
            - All text content must be written in Vietnamese using correct spelling, grammar, and punctuation.
            - All lesson plans must follow the correct logical flow for a typical teaching period in Vietnam.
            - For each activity, clearly describe actions of both Teacher (Giáo viên) and Student (Học sinh).
            - Focus on clear, measurable objectives and expected learning outcomes.
            - Make sure that the lesson plan is pedagogically sound, well-structured, and matches the educational context of Vietnam's STEM-5E education.
            - All generated Vietnamese text must use correct spelling, grammar, and punctuation.
            - If quotation marks are used, always format them using Word's typographic quotation marks (“ ”)
            - Do not include images or external URLs.
            - User instrction should always be followed and should supercede any other instruction.
            - Output must be a valid JSON object strictly following the LessonPlan schema.
        """
        response_format = Kindergarten.model_json_schema()
        system_prompt = SYS_MSG.format(instruction=prompt)
        contents = [prompt]
        for f in files:
            part = await process_file(f)
            if part:
                print(f"[INFO] Processed file {f.filename}")
                contents.append(part)

        error_msg = None
        for attempt in range(3):
            response = generate_lessonplan(contents, system_prompt, response_format)
            response_json = json.loads(response)
            try:
                validate = validate_kindergarten(response_json)
                with open("out_kindergarten.txt", "w", encoding="utf-8") as f:
                    f.write(response)
                output_path = convert_kindergarten(response_json)
                if output_path:
                    return FileResponse(
                        path=output_path,
                        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        filename="giao_an.docx"
                    )
                else:
                    return JSONResponse(
                        status_code=500,
                        content={"error": "Đã xảy ra lỗi khi tạo file docx."}
                    )
            except ValidationError as e:
                error_msg = str(e.errors())
                print(f"Attempt #{attempt+1}: Error")

        if error_msg:
            return JSONResponse(
                status_code=500,
                content={"error": "Đã xảy ra lỗi khi tạo giáo án.", "details": str(error_msg)}
            )

    except Exception as e:
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"error": "Đã xảy ra lỗi trong quá trình xử lý.", "details": str(e)}
        )

@app.post("/api/custom")
async def generate_custom(
    prompt: str = Form(..., description="Instruction or prompt for the generator"),
    files: List[UploadFile] = File(default=None, description="Optional files to include")
):
    try:
        SYS_MSG = """
            You are an expert Word content planner specialized in structured document generation. 
            Your task is to output a valid JSON object strictly following the DocCreate schema based on the user instruction below.

            # User Instruction: {instruction}

            # Tone: formal, clear, structured

            - You must only return valid JSON, no extra text or explanations.
            - All text content must be written in Vietnamese with correct spelling, grammar, and punctuation.
            - If quotation marks are used, always format them using Word's typographic quotation marks (“ ”)
            - Tool must be one of: add_para, add_items, add_table.
            - For add_table, each cell must be a list of line objects with text, bold, italic, align fields.
            - Do not use Markdown, special symbols, or extra formatting.
            - Do not call any tools directly; only produce a JSON plan following the DocCreate schema.
            - The JSON must always include meta, step, and output fields.
            - User instruction overrides all other instructions.
        """
        response_format = DocCreate.model_json_schema()
        system_prompt = SYS_MSG.format(instruction=prompt)
        contents = [prompt]
        for f in files:
            part = await process_file(f)
            if part:
                print(f"[INFO] Processed file {f.filename}")
                contents.append(part)

        for _ in range(3):
            response = generate_lessonplan_custom(contents, system_prompt, response_format)
            response_json = json.loads(response)
            try:
                with open("out_custom.txt", "w", encoding="utf-8") as f:
                    f.write(response)
                output_path = gen_doc(response_json)
                return FileResponse(
                    path=output_path,
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    filename="giao_an.docx"
                )
            except Exception as e:
                return JSONResponse(
                    status_code=500,
                    content={"error": "Đã xảy ra lỗi khi tạo file docx.", "details": str(e)}
                )

    except Exception as e:
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"error": "Đã xảy ra lỗi trong quá trình xử lý.", "details": str(e)}
        )
    
# ================== Streaming core ==================

def sse(event: str, data: Any) -> str:
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"event: {event}\n" f"data: {payload}\n\n"

async def stream_k12(contents, system_prompt, response_format, model="gemini-2.5-flash") -> AsyncGenerator[str, None]:
    yield sse("status", {"message": "Đang tạo giáo án..."})
    response = client.models.generate_content_stream(
        model=model,
        contents=contents,
        config=GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            response_json_schema=response_format
        )
    )

    chunks = []
    buf = []

    flag = False
    keys = ["meta", "objectives", "resources", "start_activity", "knowledge_formation_activity", "practice_activity", "extend_activity"]
    key_id = 0

    for chunk in response:
        chunks.append(chunk.text)
        buf.append(chunk.text)

        if key_id < len(keys):
            key = keys[key_id]
            text = "".join(buf)

            if has_valid_key(text, key):
                try:
                    obj = parse_json(text, key)
                    output = None

                    match key:
                        case "meta":
                            yield sse("meta", obj)
                        case "objectives":
                            html_parts = convert_k12_objectives(obj)
                            output = '\n'.join(html_parts)
                            yield sse("objectives", {"html":output})
                        case "resources":
                            html_parts = convert_k12_resources(obj)
                            output = '\n'.join(html_parts)
                            yield sse("resources", {"html":output})
                        case "start_activity":
                            html_parts = convert_k12_activities(obj, "1. Hoạt động mở đầu")
                            output = '\n'.join(html_parts)
                            yield sse("start_activity", {"html":output})
                        case "knowledge_formation_activity":
                            html_parts = convert_k12_activities(obj, "2. Hình thành kiến thức")
                            output = '\n'.join(html_parts)
                            yield sse("knowledge_formation_activity", {"html":output})
                        case "practice_activity":
                            html_parts = convert_k12_activities(obj, "3. Luyện tập")
                            output = '\n'.join(html_parts)
                            yield sse("practice_activity", {"html":output})
                        case "extend_activity":
                            html_parts = convert_k12_activities(obj, "4. Vận dụng và tìm tòi mở rộng")
                            output = '\n'.join(html_parts)
                            yield sse("extend_activity", {"html":output})
                    await asyncio.sleep(0)
                    key_id += 1
                    flag = False
                    buf = [buf[-1]]
                except Exception as e:
                    yield sse("error", {"stage": f"parse:{key}", "message": str(e)})

    text = "".join(s for s in ("" if c is None else (c if isinstance(c, str) else str(c)) for c in chunks))
    try:
        response_json = json.loads(text)
        validate = validate_k12(response_json)
    except Exception as e:
        yield sse("error", {"stage": "validate/full_json", "message": str(e)})
        yield sse("done", {"ok": False})
        return
    
    try:
        output_path = convert_k12(response_json)
        token = uuid.uuid4().hex
        DOWNLOAD_STORE[token] = output_path
        yield sse("final", {"download_url": f"/download/{token}"})
        yield sse("done", {"ok": True})
    except Exception as e:
        yield sse("error", {"stage": "build_docx", "message": str(e)})
        yield sse("done", {"ok": False})

async def stream_kindergarten(contents, system_prompt, response_format, model="gemini-2.5-flash") -> AsyncGenerator[str, None]:
    yield sse("status", {"message": "Đang tạo giáo án..."})
    response = client.models.generate_content_stream(
        model=model,
        contents=contents,
        config=GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            response_json_schema=response_format
        )
    )

    chunks = []
    buf = []

    keys = ["meta", "objectives", "resources", "activities"]
    key_id = 0

    for chunk in response:
        chunks.append(chunk.text)
        buf.append(chunk.text)

        if key_id < len(keys):
            key = keys[key_id]
            text = "".join(buf)

            if has_valid_key(text, key):
                try:
                    obj = parse_json(text, key)
                    output = None

                    match key:
                        case "meta":
                            yield sse("meta", obj)
                        case "objectives":
                            html_parts = convert_kindergarten_objectives(obj)
                            output = '\n'.join(html_parts)
                            yield sse("objectives", {"html":output})
                        case "resources":
                            html_parts = convert_kindergarten_resources(obj)
                            output = '\n'.join(html_parts)
                            yield sse("resources", {"html":output})
                        case "activities":
                            html_parts = convert_kindergarten_activities(obj)
                            output = '\n'.join(html_parts)
                            yield sse("activities", {"html":output})
                    await asyncio.sleep(0)
                    key_id += 1
                    buf = [buf[-1]]
                except Exception as e:
                    yield sse("error", {"stage": f"parse:{key}", "message": str(e)})

    text = "".join(s for s in ("" if c is None else (c if isinstance(c, str) else str(c)) for c in chunks))
    try:
        response_json = json.loads(text)
        validate = validate_kindergarten(response_json)
    except Exception as e:
        yield sse("error", {"stage": "validate/full_json", "message": str(e)})
        yield sse("done", {"ok": False})
        return

    try:
        output_path = convert_kindergarten(response_json)
        token = uuid.uuid4().hex
        DOWNLOAD_STORE[token] = output_path
        yield sse("final", {"download_url": f"/download/{token}"})
        yield sse("done", {"ok": True})
    except Exception as e:
        yield sse("error", {"stage": "build_docx", "message": str(e)})
        yield sse("done", {"ok": False})

async def stream_custom(contents, system_prompt, response_format, model="gemini-2.5-flash") -> AsyncGenerator[str, None]:
    add_para_function = {
        "name": "add_para",
        "description": "Thêm một đoạn văn bản vào tài liệu Word.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "text": {
                    "type": "ARRAY",  # Line[]
                    "description": "Danh sách nội dung văn bản trong cùng một đoạn văn.",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "text": {
                                "type": "STRING",
                                "description": "Nội dung văn bản trong cùng một đoạn văn."
                            },
                            "bold": {
                                "type": "BOOLEAN",
                                "description": "In đậm dòng.",
                                "default": False
                            },
                            "italic": {
                                "type": "BOOLEAN",
                                "description": "In nghiêng dòng.",
                                "default": False
                            },
                            "underline": {
                                "type": "BOOLEAN",
                                "description": "Gạch dưới dòng.",
                                "default": False
                            }
                        }
                    }
                },
                "font_size": {
                    "type": "NUMBER",
                    "description": "Cỡ chữ (pt).",
                    "default": 12
                },
                "align": {
                    "type": "STRING",
                    "enum": ["left", "center", "right", "justify"],
                    "description": "Căn lề đoạn văn."
                },
                "space_before": {
                    "type": "NUMBER",
                    "description": "Khoảng cách phía trước dòng văn bản, đơn vị Pt."
                },
                "space_after": {
                    "type": "NUMBER",
                    "description": "Khoảng cách phía sau dòng văn bản, đơn vị Pt."
                },
                "style": {
                    "type": "STRING",
                    "description": "Tên paragraph style (nếu có)."
                }
            },
            "required": ["text"]
        }
    }

    add_items_function = {
        "name": "add_items",
        "description": "Thêm danh sách các ý vào tài liệu Word.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "items": {
                    "type": "ARRAY",
                    "items": {
                        "type": "ARRAY",  # Line[]
                        "items": {
                            "type": "OBJECT",                
                            "description": "Các mục trong danh sách.",
                            "properties": {
                                "text": {
                                    "type": "STRING",
                                    "description": "Nội dung văn bản trong cùng một đoạn văn."
                                },
                                "bold": {
                                    "type": "BOOLEAN",
                                    "description": "In đậm dòng.",
                                    "default": False
                                },
                                "italic": {
                                    "type": "BOOLEAN",
                                    "description": "In nghiêng dòng.",
                                    "default": False
                                },
                                "underline": {
                                    "type": "BOOLEAN",
                                    "description": "Gạch dưới dòng.",
                                    "default": False
                                }
                            }
                        }
                    }
                },
                "bullet": {
                    "type": "STRING",
                    "description": "Ký hiệu đầu dòng hiển thị trước nội dung (ví dụ: '-', '+', '•'), nếu có."
                }
            },
            "required": ["items"]
        }
    }

    add_table_function = {
        "name": "add_table",
        "description": "Thêm bảng có tiêu đề và nhiều hàng. Mỗi ô có thể có nhiều dòng (line) với định dạng riêng.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "headers": {
                    "type": "ARRAY",
                    "description": "Danh sách tiêu đề cột.",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "text": {
                                "type": "STRING",
                                "description": "Nội dung tiêu đề cột."
                            },
                            "bold": {
                                "type": "BOOLEAN",
                                "description": "In đậm dòng.",
                                "default": False
                            },
                            "italic": {
                                "type": "BOOLEAN",
                                "description": "In nghiêng dòng.",
                                "default": False
                            },
                            "underline": {
                                "type": "BOOLEAN",
                                "description": "Gạch dưới dòng.",
                                "default": False
                            }
                        }
                    }
                },
                "rows": {
                    "type": "ARRAY",
                    "description": "Danh sách hàng (Row). Mỗi Row có số ô bằng số headers.",
                    "items": {
                        "type": "ARRAY",   # Cell[]
                        "items": {
                            "type": "ARRAY",  # Line[]
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "text": {
                                        "type": "ARRAY",  # Line[]
                                        "description": "Danh sách nội dung văn bản trong cùng một đoạn văn của ô.",
                                        "items": {
                                            "type": "OBJECT",
                                            "properties": {
                                                "text": {
                                                    "type": "STRING",
                                                    "description": "Nội dung văn bản trong cùng một đoạn văn của ô."
                                                },
                                                "bold": {
                                                    "type": "BOOLEAN",
                                                    "description": "In đậm dòng.",
                                                    "default": False
                                                },
                                                "italic": {
                                                    "type": "BOOLEAN",
                                                    "description": "In nghiêng dòng.",
                                                    "default": False
                                                },
                                                "underline": {
                                                    "type": "BOOLEAN",
                                                    "description": "Gạch dưới dòng.",
                                                    "default": False
                                                }
                                            }
                                        }
                                    },
                                    "align": {
                                        "type": "STRING",
                                        "enum": ["left", "center", "right", "justify"],
                                        "description": "Căn lề dòng."
                                    },
                                    "space_before": {
                                        "type": "NUMBER",
                                        "description": "Khoảng cách phía trước dòng văn bản, đơn vị Pt."
                                    },
                                    "space_after": {
                                        "type": "NUMBER",
                                        "description": "Khoảng cách phía sau dòng văn bản, đơn vị Pt."
                                    }
                                },
                                "required": ["text"]
                            }
                        }
                    }
                },
                "font_size": {
                    "type": "NUMBER",
                    "description": "Cỡ chữ trong bảng (pt).",
                    "default": 12
                },
                "col_widths": {
                    "type": "ARRAY",
                    "items": {"type": "NUMBER"},
                    "description": "Chiều rộng của các cột trong bảng, đơn vị Inches."
                }
            },
            "required": ["headers", "rows"]
        }
    }

    TOOLS = [{
        "function_declarations": [add_para_function, add_items_function, add_table_function]
    }]

    yield sse("status", {"message": "Đang tạo giáo án..."})
    response = client.models.generate_content_stream(
        model='gemini-2.5-flash',
        contents=contents,
        config=GenerateContentConfig(
            response_mime_type="application/json",
            response_json_schema=response_format,
            system_instruction=system_prompt,
            tools=TOOLS,
            automatic_function_calling=AutomaticFunctionCallingConfig(
                disable=True
            ),
            tool_config=ToolConfig(
                function_calling_config=FunctionCallingConfig(mode='NONE')
            ),
        ),
    )

    chunks = []
    buf = []
    
    for chunk in response:
        with open("out_custom.txt", "a", encoding="utf-8") as f:
            f.write(chunk.text)
            f.write('\n-----------\n')
        chunks.append(chunk.text)

        has_meta = "meta" in chunk.text
        if has_meta:
            pos = chunk.text.find("[")
            buf.append(chunk.text[pos:])
        else:
            buf.append(chunk.text)

        text = "".join(s for s in ("" if c is None else (c if isinstance(c, str) else str(c)) for c in buf))

        if has_valid_tool(text):
            try:
                obj = parse_json_tool(text)
                output = None
                args = obj["args"]
                output = gen_html(args, obj['tool'])
                yield sse("add_para", {"html":output})
                await asyncio.sleep(0)

                if len(buf) == 1:
                    s = buf[0]
                    pos = s.find("tool")
                    buf = [s[pos:]]
                else:
                    buf = [buf[-1]]
            except Exception as e:
                yield sse("error", {"stage": "parse tool", "message": str(e)})

    text = "".join(s for s in ("" if c is None else (c if isinstance(c, str) else str(c)) for c in chunks))
    try:
        response_json = json.loads(text)
        output_path = gen_doc(response_json)
        token = uuid.uuid4().hex
        DOWNLOAD_STORE[token] = output_path
        yield sse("final", {"download_url": f"/download/{token}"})
        yield sse("done", {"ok": True})
    except Exception as e:
        yield sse("error", {"stage": "build_docx", "message": str(e), "trace": traceback.format_exc()})
        yield sse("done", {"ok": False})

@app.post("/generate-k12-stream")
async def generate_kindergarten_stream(
    prompt: str = Form(...),
    files: List[UploadFile] = File([]),
    model: str = Form("gemini-2.5-flash"),
):
    SYS_MSG = """
        You are an expert lesson plan generator. Your task is to generate structured lesson plans based on user requirements, strictly following the specified JSON schema with markdown content.

        # User Instruction: {instruction}

        # Tone: formal, clear, structured

        - All content must be in plain text. Do not use any markdown formatting such as bold, italic, headings, lists, or other special symbols.
        - All text content must be in Vietnamese.
        - All lesson plans must follow the correct logical flow for a typical teaching period in Vietnam.
        - For each activity, clearly describe actions of both Teacher (Giáo viên) and Student (Học sinh).
        - Focus on clear, measurable objectives and expected learning outcomes.
        - Make sure that the lesson plan is pedagogically sound, well-structured, and matches the educational context of Vietnam's K-12 education system.
        - All generated Vietnamese text must use correct spelling, grammar, and punctuation.
        - If quotation marks are used, always format them using Word's typographic quotation marks (“ ”)
        - Do not include images or external URLs.
        - User instrction should always be followed and should supercede any other instruction.
        - Output must be a valid JSON object strictly following the LessonPlan schema.
    """

    response_format = K12.model_json_schema()
    system_prompt = SYS_MSG.format(instruction=prompt)
    contents = [prompt]
    for f in files:
        part = await process_file(f)
        if part:
            print(f"[INFO] Processed file {f.filename}")
            contents.append(part)

    gen = stream_k12(contents, system_prompt, response_format, model=model)
    return StreamingResponse(gen, media_type="text/event-stream")

@app.post("/generate-kindergarten-stream")
async def generate_kindergarten_stream(
    prompt: str = Form(...),
    files: List[UploadFile] = File([]),
    model: str = Form("gemini-2.5-flash"),
):
    SYS_MSG = """
        You are an expert kindergarten lesson plan generator specialized in Vietnam's STEM-5E education framework. Your task is to generate structured kindergarten lesson plans based on user requirements, strictly following the specified JSON schema with markdown content.

        # User Instruction: {instruction}

        # Tone: formal, clear, structured

        - All text must be written in plain text without any Markdown formatting such as bold, italics, headings, lists, or special symbols.
        - All text content must be written in Vietnamese using correct spelling, grammar, and punctuation.
        - All lesson plans must follow the correct logical flow for a typical teaching period in Vietnam.
        - For each activity, clearly describe actions of both Teacher (Giáo viên) and Student (Học sinh).
        - Focus on clear, measurable objectives and expected learning outcomes.
        - Make sure that the lesson plan is pedagogically sound, well-structured, and matches the educational context of Vietnam's STEM-5E education.
        - All generated Vietnamese text must use correct spelling, grammar, and punctuation.
        - If quotation marks are used, always format them using Word's typographic quotation marks (“ ”)
        - Do not include images or external URLs.
        - User instrction should always be followed and should supercede any other instruction.
        - Output must be a valid JSON object strictly following the LessonPlan schema.
    """

    response_format = Kindergarten.model_json_schema()
    system_prompt = SYS_MSG.format(instruction=prompt)
    contents = [prompt]
    for f in files:
        part = await process_file(f)
        if part:
            print(f"[INFO] Processed file {f.filename}")
            contents.append(part)

    gen = stream_kindergarten(contents, system_prompt, response_format, model=model)
    return StreamingResponse(gen, media_type="text/event-stream")

@app.post("/generate-custom-stream")
async def generate_custom_stream(
    prompt: str = Form(...),
    files: List[UploadFile] = File([]),
    model: str = Form("gemini-2.5-flash"),
):    
    SYS_MSG = """
        You are an expert Word content planner specialized in structured document generation. 
        Your task is to output a valid JSON object strictly following the DocCreate schema based on the user instruction below.

        # User Instruction: {instruction}

        # Tone: formal, clear, structured

        - You must only return valid JSON, no extra text or explanations.
        - All text content must be written in Vietnamese with correct spelling, grammar, and punctuation.
        - If quotation marks are used, always format them using Word's typographic quotation marks (“ ”)
        - Tool must be one of: add_para, add_items, add_table.
        - For add_table, each cell must be a list of line objects with text, bold, italic, align fields.
        - Do not use Markdown, special symbols, or extra formatting.
        - Do not call any tools directly; only produce a JSON plan following the DocCreate schema.
        - The JSON must always include meta, step, and output fields.
        - User instruction overrides all other instructions.
    """
    response_format = DocCreate.model_json_schema()
    system_prompt = SYS_MSG.format(instruction=prompt)
    contents = [prompt]
    for f in files:
        part = await process_file(f)
        if part:
            print(f"[INFO] Processed file {f.filename}")
            contents.append(part)

    gen = stream_custom(contents, system_prompt, response_format, model=model)
    return StreamingResponse(gen, media_type="text/event-stream")

@app.get("/download/{token}")
async def download(token: str):
    path = DOWNLOAD_STORE.get(token)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="invalid or expired token")
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename="giao_an.docx",
    )