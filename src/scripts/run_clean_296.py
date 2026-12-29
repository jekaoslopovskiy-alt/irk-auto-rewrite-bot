import asyncio
import os
from pathlib import Path
from src.services.watermark import WatermarkService
from src.database.session import async_session_factory
from src.database.models import MediaItem, Post
from sqlalchemy import select

async def main():
    wm = WatermarkService()
    video_path = "media/1bbdc0cb16b1438e926a78514b138a4b.mp4"
    
    print(f"Applying watermark & cleaning to {video_path}...")
    res = await wm.apply_watermark_to_video(video_path)
    print(f"Result path: {res}")
    
    new_size = Path(video_path).stat().st_size
    print(f"New video size on disk: {new_size} bytes")
    
    # Update MediaItem in DB
    async with async_session_factory() as session:
        result = await session.execute(select(MediaItem).where(MediaItem.post_id == 296))
        media_item = result.scalar_one_or_none()
        if media_item:
            media_item.file_size = new_size
            await session.commit()
            print(f"Updated MediaItem #{media_item.id} with file_size={new_size}")

if __name__ == "__main__":
    asyncio.run(main())

