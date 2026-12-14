import os
import json
import uuid
import time
import shutil
import asyncio
import urllib.parse
import subprocess
from pathlib import Path
from typing import Dict, Any, List

import requests
import edge_tts
from PIL import Image, ImageDraw
from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from google import genai

app = FastAPI(title="AI Manhua Long-Video Engine")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

JOBS_DIR = Path("/app/jobs") if Path("/app").exists() else Path("./jobs")
JOBS_DIR.mkdir(parents=True, exist_ok=True)

JOBS: Dict[str, Dict[str, Any]] = {}


class VideoRequest(BaseModel):
    gemini_api_key: str
    topic: str
    duration_minutes: int = 60
    art_style: str = "Manhua fantasy anime, sharp lineart, dramatic cinematic lighting, 4k"
    voice_mode: str = "drama_mix"


def get_audio_duration(audio_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path)
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    try:
        dur = float(res.stdout.strip())
        return max(dur, 2.0)
    except Exception:
        return 4.0

def _split_tts_chunks(text: str, max_len: int = 160) -> List[str]:
    for sep in ["।", ".", "?", "!", "\n"]:
        text = text.replace(sep, sep + "|")
    parts = [p.strip() for p in text.split("|") if p.strip()]
    chunks: List[str] = []
    for part in parts:
        if len(part) <= max_len:
            chunks.append(part)
        else:
            words = part.split()
            cur = ""
            for w in words:
                if len(cur) + len(w) + 1 <= max_len:
                    cur = (cur + " " + w).strip()
                else:
                    if cur:
                        chunks.append(cur)
                    cur = w
            if cur:
                chunks.append(cur)
    return chunks or [text[:max_len]]


def _google_tts_fallback(text: str, speaker: str, voice_mode: str, out_path: Path):
    chunks = _split_tts_chunks(text, 160)
    raw_mp3 = out_path.with_suffix(".raw.mp3")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"}
    with open(raw_mp3, "wb") as f:
        for chunk in chunks:
            r = requests.get(
                "https://translate.googleapis.com/translate_tts",
                params={"ie": "UTF-8", "client": "gtx", "tl": "hi", "q": chunk},
                headers=headers,
                timeout=20,
            )
            r.raise_for_status()
            f.write(r.content)
            time.sleep(0.15)

    pitch_factor = 0.94
    tempo = 1.12
    if voice_mode == "female_lead" or (voice_mode == "drama_mix" and speaker == "female"):
        pitch_factor = 1.14
        tempo = 1.02
    elif voice_mode == "drama_mix" and speaker == "system":
        pitch_factor = 1.08
        tempo = 1.15

    adj_tempo = max(0.5, min(2.0, tempo / pitch_factor))
    af = f"asetrate=24000*{pitch_factor},aresample=24000,atempo={adj_tempo:.3f}"
    res = subprocess.run(
        ["ffmpeg", "-y", "-i", str(raw_mp3), "-af", af, str(out_path)],
        capture_output=True,
    )
    if res.returncode != 0 or not out_path.exists():
        shutil.move(str(raw_mp3), str(out_path))
    elif raw_mp3.exists():
        raw_mp3.unlink()


async def synthesize_voice(text: str, speaker: str, voice_mode: str, out_path: Path):
    voice = "hi-IN-MadhurNeural"
    rate = "+8%"
    pitch = "+0Hz"

    if voice_mode == "female_lead":
        voice = "hi-IN-SwaraNeural"
    elif voice_mode == "drama_mix":
        if speaker == "female":
            voice = "hi-IN-SwaraNeural"
            rate = "+6%"
        elif speaker == "system":
            voice = "hi-IN-MadhurNeural"
            rate = "+14%"
            pitch = "+18Hz"
        else:
            voice = "hi-IN-MadhurNeural"
            rate = "+8%"

    try:
        communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
        await communicate.save(str(out_path))
    except Exception:
        await asyncio.to_thread(_google_tts_fallback, text, speaker, voice_mode, out_path)
    


def generate_anime_image(prompt: str, art_style: str, out_path: Path, seed: int):
    full_prompt = f"{art_style}, {prompt}, no text, no watermark, masterpiece"
    encoded = urllib.parse.quote(full_prompt)
    url = f"https://image.pollinations.ai/prompt/{encoded}?width=1280&height=720&model=flux&seed={seed}&nologo=true"

    for attempt in range(3):
        try:
            resp = requests.get(url, timeout=45)
            if resp.status_code == 200 and len(resp.content) > 5000:
                with open(out_path, "wb") as f:
                    f.write(resp.content)
                with Image.open(out_path) as img:
                    img = img.convert("RGB").resize((1280, 720))
                    img.save(out_path, "JPEG", quality=90)
                return
        except Exception:
            time.sleep(2)

    img = Image.new("RGB", (1280, 720), color=(18, 22, 38))
    draw = ImageDraw.Draw(img)
    for y in range(720):
        r = int(18 + (y / 720) * 35)
        g = int(22 + (y / 720) * 20)
        b = int(38 + (y / 720) * 65)
        draw.line([(0, y), (1280, y)], fill=(r, g, b))
    img.save(out_path, "JPEG", quality=85)


def write_srt(text: str, duration: float, srt_path: Path):
    words = text.split()
    chunks = [" ".join(words[i:i + 9]) for i in range(0, len(words), 9)]
    if not chunks:
        chunks = [text]
    step = duration / len(chunks)

    def fmt_time(sec: float) -> str:
        hrs = int(sec // 3600)
        mins = int((sec % 3600) // 60)
        secs = int(sec % 60)
        ms = int((sec - int(sec)) * 1000)
        return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"

    lines = []
    for idx, chunk in enumerate(chunks):
        start_t = idx * step
        end_t = min((idx + 1) * step, duration)
        lines.append(f"{idx + 1}\n{fmt_time(start_t)} --> {fmt_time(end_t)}\n{chunk}\n")

    srt_path.write_text("\n".join(lines), encoding="utf-8")


def render_scene_clip(img_path: Path, audio_path: Path, srt_path: Path, out_clip: Path, duration: float, idx: int):
    frames = max(int(duration * 24), 48)
    if idx % 2 == 0:
        zoom_expr = "min(zoom+0.0008,1.15)"
        x_expr = "iw/2-(iw/zoom/2)"
    else:
        zoom_expr = "if(eq(on,1),1.15,max(zoom-0.0008,1.0))"
        x_expr = "iw/2-(iw/zoom/2)"

    srt_escaped = str(srt_path).replace("\\", "/").replace(":", "\\:")
    vf = (
        f"scale=1280:720,"
        f"zoompan=z='{zoom_expr}':x='{x_expr}':y='ih/2-(ih/zoom/2)':d={frames}:s=1280x720:fps=24,"
        f"subtitles='{srt_escaped}':force_style='FontName=Noto Sans Devanagari,FontSize=22,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BackColour=&H80000000,BorderStyle=3,Outline=2,Shadow=1,MarginV=36'"
    )

    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-i", str(img_path),
        "-i", str(audio_path),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest", "-pix_fmt", "yuv420p",
        str(out_clip)
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def concat_videos(video_list: List[Path], output_path: Path):
    list_file = output_path.parent / f"concat_{uuid.uuid4().hex[:6]}.txt"
    content = "\n".join([f"file '{v.resolve()}'" for v in video_list])
    list_file.write_text(content, encoding="utf-8")

    cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(list_file),
        "-c", "copy",
        str(output_path)
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    list_file.unlink(missing_ok=True)


def generate_chapter_scenes(client: genai.Client, topic: str, chapter_num: int, total_chapters: int, prev_summary: str) -> Dict[str, Any]:
    prompt = f"""
You are a master Hindi Manhua / Donghua YouTube storyteller (like 'अजेय ड्रामा' and viral Super-System / Reincarnation channels).
Story Topic: {topic}
Current Chapter: {chapter_num} of {total_chapters}
Previous Story Summary: {prev_summary if prev_summary else "Start of the story. Hook the viewer immediately with betrayal, mystery, or system awakening."}

Write Chapter {chapter_num} in dramatic, fast-paced, addictive spoken Hindi (Devanagari script).
Generate EXACTLY 24 scenes for this chapter (each scene will be ~20-25 seconds of narration, making ~9-10 minutes per chapter).
Return ONLY valid JSON with this exact schema:
{{
  "chapter_summary": "2-sentence summary of what happened in this chapter for continuity",
  "scenes": [
    {{
      "speaker": "narrator",
      "hindi_text": "45 to 65 words of gripping Hindi narration or dialogue for this scene.",
      "image_prompt": "Detailed English visual prompt describing the anime/manhua scene, character expression, camera angle, background, lighting"
    }}
  ]
}}
Allowed values for "speaker": "narrator", "system", "female".
"""
    response = client.models.generate_content(model="gemini-3.5-flash-lite",
        contents=prompt,
        config={"response_mime_type": "application/json"}
    )
    return json.loads(response.text)


async def run_video_pipeline(job_id: str, req: VideoRequest):
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        client = genai.Client(api_key=req.gemini_api_key)
        total_chapters = max(1, round(req.duration_minutes / 10))
        prev_summary = ""
        chapter_files: List[Path] = []

        for ch in range(1, total_chapters + 1):
            JOBS[job_id]["status"] = "processing"
            JOBS[job_id]["stage"] = f"अध्याय {ch}/{total_chapters}: हिंदी स्क्रिप्ट लिखी जा रही है..."
            JOBS[job_id]["progress"] = int(((ch - 1) / total_chapters) * 90)

            ch_data = generate_chapter_scenes(client, req.topic, ch, total_chapters, prev_summary)
            prev_summary = ch_data.get("chapter_summary", "")
            scenes = ch_data.get("scenes", [])

            ch_dir = job_dir / f"ch_{ch}"
            ch_dir.mkdir(exist_ok=True)
            scene_clips: List[Path] = []

            for idx, scene in enumerate(scenes):
                JOBS[job_id]["stage"] = f"अध्याय {ch}/{total_chapters} • सीन {idx + 1}/{len(scenes)}: एनीमे इमेज व हिंदी आवाज़ बन रही है..."
                scene_progress = ((ch - 1) + ((idx + 1) / max(len(scenes), 1))) / total_chapters
                JOBS[job_id]["progress"] = min(int(scene_progress * 92), 92)

                img_path = ch_dir / f"s_{idx}.jpg"
                aud_path = ch_dir / f"s_{idx}.mp3"
                srt_path = ch_dir / f"s_{idx}.srt"
                clip_path = ch_dir / f"s_{idx}.mp4"

                generate_anime_image(scene["image_prompt"], req.art_style, img_path, seed=ch * 1000 + idx)
                await synthesize_voice(scene["hindi_text"], scene.get("speaker", "narrator"), req.voice_mode, aud_path)
                dur = get_audio_duration(aud_path)
                write_srt(scene["hindi_text"], dur, srt_path)
                render_scene_clip(img_path, aud_path, srt_path, clip_path, dur, idx)

                scene_clips.append(clip_path)
                img_path.unlink(missing_ok=True)
                aud_path.unlink(missing_ok=True)
                srt_path.unlink(missing_ok=True)

            ch_out = job_dir / f"chapter_{ch}.mp4"
            concat_videos(scene_clips, ch_out)
            chapter_files.append(ch_out)
            shutil.rmtree(ch_dir, ignore_errors=True)

        JOBS[job_id]["stage"] = "सभी अध्यायों को जोड़कर फाइनल HD MP4 वीडियो तैयार की जा रही है..."
        JOBS[job_id]["progress"] = 96

        final_video = job_dir / "final_manhua_story.mp4"
        concat_videos(chapter_files, final_video)

        for cf in chapter_files:
            cf.unlink(missing_ok=True)

        JOBS[job_id]["status"] = "completed"
        JOBS[job_id]["progress"] = 100
        JOBS[job_id]["stage"] = "वीडियो पूरी तरह तैयार है!"
        JOBS[job_id]["download_url"] = f"/api/download/{job_id}"

    except Exception as e:
        JOBS[job_id]["status"] = "failed"
        JOBS[job_id]["stage"] = f"त्रुटि: {str(e)}"


@app.get("/")
def health_check():
    return {"status": "online", "engine": "AI Manhua Long-Video Studio"}


@app.post("/api/create-video")
async def create_video(req: VideoRequest, background_tasks: BackgroundTasks):
    job_id = uuid.uuid4().hex[:10]
    JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 1,
        "stage": "कतार में जोड़ा गया...",
        "download_url": None
    }
    background_tasks.add_task(run_video_pipeline, job_id, req)
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    if job_id not in JOBS:
        raise HTTPException(status_code=404, detail="Job not found")
    return JOBS[job_id]


@app.get("/api/download/{job_id}")
def download_video(job_id: str):
    video_path = JOBS_DIR / job_id / "final_manhua_story.mp4"
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="Video not ready")
    return FileResponse(path=video_path, media_type="video/mp4", filename=f"manhua_story_{job_id}.mp4")
      
