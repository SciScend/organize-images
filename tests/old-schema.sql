BEGIN TRANSACTION;
CREATE TABLE embeddings (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    model    TEXT NOT NULL,
    mtime    REAL NOT NULL,
    vec      BLOB NOT NULL
);
INSERT INTO "embeddings" VALUES(1,'m',1.0,X'0011');
CREATE TABLE image_tags (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE, source TEXT NOT NULL DEFAULT 'manual', score REAL, note TEXT, was TEXT,
    PRIMARY KEY (image_id, tag_id)
);
INSERT INTO "image_tags" VALUES(1,1,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(2,1,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(2,2,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(3,2,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(6,3,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(3,4,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(4,4,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(1,5,'manual',NULL,NULL,NULL);
INSERT INTO "image_tags" VALUES(1,6,'auto',NULL,'разпознато от модела',NULL);
INSERT INTO "image_tags" VALUES(2,7,'manual',NULL,'разпознато от модела','auto');
INSERT INTO "image_tags" VALUES(3,8,'text',0.8,'общи думи: сметка',NULL);
INSERT INTO "image_tags" VALUES(4,9,'folder',NULL,'от името на папката',NULL);
CREATE TABLE images (
    id      INTEGER PRIMARY KEY,
    path    TEXT UNIQUE NOT NULL,
    name    TEXT NOT NULL,
    size    INTEGER NOT NULL,
    mtime   REAL NOT NULL,
    width   INTEGER,
    height  INTEGER,
    taken   TEXT,
    missing INTEGER NOT NULL DEFAULT 0,
    rotation INTEGER NOT NULL DEFAULT 0  -- degrees clockwise, set by the user; the file is not changed
);
INSERT INTO "images" VALUES(1,'/sample/pics/vila.jpg','vila.jpg',1001,1600000001.0,640,480,'2020-05-01 10:00:00',0,0);
INSERT INTO "images" VALUES(2,'/sample/pics/kuche.jpg','kuche.jpg',1002,1600000002.0,640,480,'2020-05-02 10:00:00',0,90);
INSERT INTO "images" VALUES(3,'/sample/pics/smetka1.jpg','smetka1.jpg',1003,1600000003.0,640,480,'2020-05-03 10:00:00',0,0);
INSERT INTO "images" VALUES(4,'/sample/pics/smetka2.jpg','smetka2.jpg',1004,1600000004.0,640,480,'2020-05-04 10:00:00',0,0);
INSERT INTO "images" VALUES(5,'/sample/pics/IMG_20230615_123456.jpg','IMG_20230615_123456.jpg',1005,1600000005.0,640,480,NULL,0,0);
INSERT INTO "images" VALUES(6,'/sample/pics/gone.jpg','gone.jpg',1006,1600000006.0,640,480,NULL,1,0);
CREATE TABLE ocr (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    mtime    REAL NOT NULL,
    text     TEXT NOT NULL,
    norm     TEXT NOT NULL,
    file_mtime REAL,  -- set when the text comes from a .md file (see ocr.py), which Tesseract never overwrites
    review   INTEGER NOT NULL DEFAULT 0  -- the .md file asks for its text to be checked by hand
);
INSERT INTO "ocr" VALUES(3,1.0,'Сметка за ТОК','сметка за ток',5.0,1);
INSERT INTO "ocr" VALUES(4,1.0,'Сметка за вода','сметка за вода',NULL,0);
CREATE TABLE ocr_requests (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE
);
INSERT INTO "ocr_requests" VALUES(1);
CREATE TABLE rejected (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (image_id, tag_id)
);
INSERT INTO "rejected" VALUES(4,10);
INSERT INTO "rejected" VALUES(3,5);
CREATE TABLE roots (
    id   INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL
);
INSERT INTO "roots" VALUES(1,'/sample/pics');
CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO "settings" VALUES('vocab_seeded','1');
INSERT INTO "settings" VALUES('max_auto_tags','8');
INSERT INTO "settings" VALUES('ocr_enabled','1');
INSERT INTO "settings" VALUES('ocr_tags','документ, договор');
CREATE TABLE tags (
    id   INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL
);
INSERT INTO "tags" VALUES(1,'"стара къща"');
INSERT INTO "tags" VALUES(2,'стара къща');
INSERT INTO "tags" VALUES(3,'липсва');
INSERT INTO "tags" VALUES(4,'ток');
INSERT INTO "tags" VALUES(5,'"голяма вила"');
INSERT INTO "tags" VALUES(6,'море');
INSERT INTO "tags" VALUES(7,'куче');
INSERT INTO "tags" VALUES(8,'"стара сметка"');
INSERT INTO "tags" VALUES(9,'папка');
INSERT INTO "tags" VALUES(10,'вода');
CREATE TABLE text_rules (
    id    INTEGER PRIMARY KEY,
    words TEXT NOT NULL,
    tag   TEXT NOT NULL
);
INSERT INTO "text_rules" VALUES(1,'ЕВН, електроенергия','ток');
INSERT INTO "text_rules" VALUES(2,'сметка','"стара сметка"');
CREATE TABLE vocab (
    tag     TEXT PRIMARY KEY,
    prompt  TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);
INSERT INTO "vocab" VALUES('куче','a photo of a dog',1);
INSERT INTO "vocab" VALUES('море','a photo of the sea',1);
INSERT INTO "vocab" VALUES('бойлер','a photo of my own boiler',0);
CREATE INDEX idx_image_tags_tag ON image_tags(tag_id);
COMMIT;
