from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI()

@app.get("/")
async def read_root():
	return JSONResponse(content={"message": "Welcome to FastAPI!"})
	
if __name__ == "__main__":
	import uvicorn
	uvicorn.run("web.app:app", host="0.0.0.0", port=8000, reload=True)

