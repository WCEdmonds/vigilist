FROM python:3.13-slim

WORKDIR /app

# System deps for Pillow, DejaVu fonts for PDF annotation index pages, and
# headless LibreOffice (no GUI) to convert Word/PowerPoint/Excel files to PDF
# for "Prepare pages". Liberation + Carlito/Caladea are metric-compatible with
# Arial/Times/Courier and Calibri/Cambria, so Office layouts don't reflow.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libjpeg62-turbo-dev \
    zlib1g-dev \
    fonts-dejavu-core \
    fonts-liberation \
    fonts-crosextra-carlito \
    fonts-crosextra-caladea \
    pst-utils \
    libreoffice-writer-nogui \
    libreoffice-impress-nogui \
    libreoffice-calc-nogui \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
