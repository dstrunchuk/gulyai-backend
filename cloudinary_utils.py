import os
import io
import logging
import asyncio
from urllib.parse import urlparse, unquote
from dotenv import load_dotenv
import cloudinary
import cloudinary.uploader
from PIL import Image, ImageOps, UnidentifiedImageError
from fastapi import HTTPException
load_dotenv()

def config():
    cloudinary.config(cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),api_key=os.getenv("CLOUDINARY_API_KEY"),api_secret=os.getenv("CLOUDINARY_API_SECRET"),secure=True)

def normalize_photo(data):
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width*image.height>30_000_000: raise ValueError("large image")
            image=ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((600,600))
            out=io.BytesIO();image.save(out,"JPEG",quality=85)
            return out.getvalue()
    except (UnidentifiedImageError,ValueError,OSError,Image.DecompressionBombError):
        raise HTTPException(422,"Выбери обычное фото JPG или PNG")

async def upload_photo(file):
    data=await file.read(6*1024*1024+1)
    if len(data)>6*1024*1024:raise HTTPException(413,"Фото должно быть менее 6 МБ")
    jpeg=await asyncio.to_thread(normalize_photo,data)
    config()
    result=await asyncio.to_thread(cloudinary.uploader.upload,jpeg,folder="gulyai_profiles",resource_type="image",format="jpg")
    return result["secure_url"]

def remove_photo(url):
    if not url:return
    try:
        parsed=urlparse(url)
        if parsed.hostname!="res.cloudinary.com":return
        filename=unquote(parsed.path).split("/")[-1].rsplit(".",1)[0]
        if not filename:return
        config();cloudinary.uploader.destroy("gulyai_profiles/"+filename)
    except Exception:logging.getLogger("gulyai").warning("Не удалось удалить старое фото")
