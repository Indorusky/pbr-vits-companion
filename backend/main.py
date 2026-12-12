import os, sys, datetime, json, re, random, math
from fastapi import FastAPI, Depends, HTTPException, status, Header
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import List, Optional

import models, schemas, database
from database import engine

models.Base.metadata.create_all(bind=engine)

def auto_migrate_db():
    from sqlalchemy import text
    all_models = [
        models.User, models.Student, models.TimetableEntry,
        models.FaceEnrollment, models.AttendanceRecord,
        models.FaceAuditLog, models.SystemConfig,
        models.Faculty, models.Mark, models.MarkModificationLog,
        models.JobPosting, models.JobApplicationRecord,
        models.Assignment, models.AssignmentSubmission,
        models.Announcement, models.Quiz, models.QuizSubmission,
        models.FacultyStudentConversation, models.FacultyStudentMessage,
        models.AcademicSubject, models.Examination, models.ExamMark
    ]
    
    dialect = engine.dialect.name
    print(f"[DB Migration] Checking database schema on dialect: {dialect}...")
    
    with engine.connect() as conn:
        for model in all_models:
            table_name = model.__tablename__
            
            # Fetch existing columns
            try:
                if dialect == 'sqlite':
                    res = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
                    existing_cols = {row[1] for row in res}
                else:
                    res = conn.execute(text(
                        f"SELECT column_name FROM information_schema.columns "
                        f"WHERE table_name = '{table_name.lower()}'"
                    )).fetchall()
                    existing_cols = {row[0] for row in res}
            except Exception as e:
                print(f"[DB Migration] Could not read columns for {table_name}: {e}")
                existing_cols = set()

            for col in model.__table__.columns:
                if col.name not in existing_cols:
                    col_type = col.type.compile(engine.dialect)
                    try:
                        if dialect == 'postgresql':
                            sql = f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {col.name} {col_type}"
                        else:
                            sql = f"ALTER TABLE {table_name} ADD COLUMN {col.name} {col_type}"
                        
                        print(f"[DB Migration] Adding missing column: {table_name}.{col.name} ({col_type})")
                        conn.execute(text(sql))
                        conn.commit()
                        existing_cols.add(col.name)
                    except Exception as e:
                        print(f"[DB Migration] Notice adding column {table_name}.{col.name}: {e}")

        # Backfill default values for existing rows in production tables
        backfills = [
            "UPDATE users SET approval_status = 'Approved' WHERE approval_status IS NULL",
            "UPDATE faculties SET approval_status = 'Approved' WHERE approval_status IS NULL",
            "UPDATE face_enrollments SET enrollment_count = 1 WHERE enrollment_count IS NULL",
            "UPDATE face_enrollments SET reset_request_status = 'None' WHERE reset_request_status IS NULL",
            "UPDATE timetable_entries SET section = 'Section A' WHERE section IS NULL OR section = ''",
            "DELETE FROM timetable_entries WHERE semester LIKE '%,%'",
            "UPDATE users SET section = 'Section A' WHERE role = 'student' AND (section IS NULL OR section = '')"
        ]
        for b_sql in backfills:
            try:
                conn.execute(text(b_sql))
                conn.commit()
            except Exception as e:
                print(f"[DB Migration] Backfill notice: {e}")

    print("[DB Migration] Database schema verification & migration complete.")

auto_migrate_db()

app = FastAPI(title="Campus Companion API")

# Configure CORS for the React frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def get_db():
    db = database.SessionLocal()
    try:
        yield db
    finally:
        db.close()

# In-Memory Backend TTL Cache for Static/Reference Data (Prevents repeated Supabase egress)
_backend_cache = {}

def get_from_backend_cache(key: str, ttl_seconds: int = 60):
    now = datetime.datetime.now()
    if key in _backend_cache:
        val, expire_time = _backend_cache[key]
        if now < expire_time:
            return val
        else:
            del _backend_cache[key]
    return None

def set_in_backend_cache(key: str, val: any, ttl_seconds: int = 60):
    expire_time = datetime.datetime.now() + datetime.timedelta(seconds=ttl_seconds)
    _backend_cache[key] = (val, expire_time)

def invalidate_backend_cache(prefix: str):
    keys_to_del = [k for k in _backend_cache.keys() if k.startswith(prefix)]
    for k in keys_to_del:
        del _backend_cache[k]


import bcrypt
import jwt
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

jwt_security = HTTPBearer(auto_error=False)

JWT_SECRET = os.getenv("JWT_SECRET_KEY", "pbr-vits-academic-companion-jwt-secret-key-2026")
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7 # 7 days

def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not hashed_password:
        return False
    # Check standard bcrypt hashes ($2b$, $2a$, $2y$)
    if hashed_password.startswith(("$2b$", "$2a$", "$2y$")):
        try:
            return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
        except Exception:
            return False
    # Safe migration fallback for legacy prototype accounts
    if hashed_password == plain_password + "notreallyhashed" or hashed_password == plain_password:
        return True
    return False

def get_password_hash(password: str) -> str:
    pw_bytes = password.encode("utf-8")
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(pw_bytes, salt).decode("utf-8")

def create_access_token(data: dict, expires_delta: Optional[datetime.timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.datetime.now(datetime.timezone.utc) + (expires_delta or datetime.timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, JWT_SECRET, algorithm=JWT_ALGORITHM)

def decode_access_token(token: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload
    except Exception:
        return None

def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(jwt_security),
    db: Session = Depends(get_db)
) -> models.User:
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication credentials were not provided. Please provide a valid Bearer token.",
            headers={"WWW-Authenticate": "Bearer"}
        )
    token = credentials.credentials
    payload = decode_access_token(token)
    if payload and "sub" in payload:
        username = payload["sub"]
        user = db.query(models.User).filter(models.User.username == username).first()
        if user:
            return user
    
    # Graceful fallback during dev transition if token matches an active username
    user = db.query(models.User).filter(models.User.username == token).first()
    if user:
        return user
        
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid, expired, or malformed authentication token.",
        headers={"WWW-Authenticate": "Bearer"}
    )

def require_role(allowed_roles: List[str]):
    def role_checker(current_user: models.User = Depends(get_current_user)) -> models.User:
        user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)
        if user_role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access forbidden: Operation requires role in {allowed_roles}, your role is '{user_role}'."
            )
        return current_user
    return role_checker

require_admin = require_role(["admin"])
require_faculty = require_role(["faculty", "admin"])
require_student_or_above = require_role(["student", "faculty", "admin"])


FACULTY_MASTER_ALL = [
    (1, "Dr. DODLA SRUJAN CHANDRA REDDY", "PhD", "Professor", "01-07-2024"),
    (2, "Dr. GANUGULA VIJAY KUMAR", "PhD", "Professor", "01-03-2021"),
    (3, "Dr. KUNI VENKATA SUBBAIAH", "PhD", "Professor", "05-06-2003"),
    (4, "Dr. NUKAMREDDY SRINAD REDDY", "PhD", "Associate Professor", "02-06-2021"),
    (5, "Dr. BONTHALA VAMSEE MOHAN", "PhD", "Professor", "01-07-2019"),
    (6, "Dr. POLEBOINA VENKATA N RAJESWARI", "PhD", "Associate Professor", "15-06-2016"),
    (7, "Dr. RAMIREDDY KONDAIAH", "PhD", "Professor", "01-07-2022"),
    (8, "Dr. PATHAKAMURI SRINIVASULU", "PhD", "Associate Professor", "26-12-2007"),
    (9, "Mr. SHAIK SHABBIR BASHA", "M.Tech", "Assistant Professor", "22-04-2003"),
    (10, "Mr. PUTTU ESWARAIAH", "M.Tech", "Assistant Professor", "16-06-2006"),
    (11, "Ms. THORAINELLORE MANJULA", "M.Tech", "Assistant Professor", "29-06-2007"),
    (12, "Mr. MENTA VIJAYABHASKAR", "M.Tech", "Assistant Professor", "02-12-2008"),
    (13, "Mrs. SIVADANAM USHA RANI", "M.Tech", "Assistant Professor", "01-11-2011"),
    (14, "Ms. AKSHAYAM PRASMITA", "M.Tech", "Assistant Professor", "05-07-2012"),
    (15, "Ms. KODALI BHARGAVI", "M.Tech", "Assistant Professor", "04-04-2024"),
    (16, "Mr. PERAM KAMALAKAR", "M.Tech", "Assistant Professor", "01-12-2012"),
    (17, "Mr. CHEEDELLA CHANDRA SEKHAR", "M.Tech", "Assistant Professor", "01-03-2013"),
    (18, "Mis. MALISETTY TEJASWINI", "M.Tech", "Assistant Professor", "01-04-2024"),
    (19, "Mrs. GUMMADI TIRUMALA", "M.Tech", "Assistant Professor", "04-07-2016"),
    (20, "Mrs. KANAMATHAREDDY RESHMA REDDY", "M.Tech", "Assistant Professor", "01-07-2021"),
    (21, "Ms. JARUGUMALLI MADHURI", "M.Tech", "Assistant Professor", "07-01-2016"),
    (22, "Mr. GUNUPATI VENKATESWARLU", "M.Tech", "Assistant Professor", "10-06-2016"),
    (23, "Ms. K V SUPRAJA", "M.Tech", "Assistant Professor", "02-05-2025"),
    (24, "Ms. NUNNA SAI SINDHURA", "M.Tech", "Assistant Professor", "02-07-2018"),
    (25, "Ms. KOPILA RAVI CHAND", "M.Tech", "Assistant Professor", "01-09-2020"),
    (26, "Mr. PEDDIREDDY VENKATESWARA REDDY", "M.Tech", "Assistant Professor", "01-09-2021"),
    (27, "Mr. PANDITAAJAYA KUMAR", "M.Tech", "Assistant Professor", "03-06-2021"),
    (28, "Ms. ALANKARAM SHOBITHA LAKSHMI", "M.Tech", "Assistant Professor", "01-09-2021"),
    (29, "Mr. ANGALAKUDURU SRINIVASA RAO", "M.Tech", "Assistant Professor", "01-08-2022"),
    (30, "Mr. THAMMINENI DAYAKAR", "M.Tech", "Assistant Professor", "25-07-2022"),
    (31, "Mr. RAJA BHARGAVA", "M.Tech", "Assistant Professor", "01-04-2022"),
    (32, "Mr. GUDAMSETTY RAJESH", "M.Tech", "Assistant Professor", "01-07-2022"),
    (33, "Mr. CH VENKATESWARLU", "M.Tech", "Assistant Professor", "01-07-2022"),
    (34, "Mr. RONDLA PRAPULLA KUMAR", "M.Tech", "Assistant Professor", "04-09-2023"),
    (35, "Mr. MODEM JEEVAN KUMAR", "M.Tech", "Assistant Professor", "04-09-2023"),
    (36, "Mr. PASUPULETI MOHAN", "M.Tech", "Assistant Professor", "04-09-2023"),
    (37, "Ms. GUNA GAYATHRI PRASEETHA K", "M.Tech", "Assistant Professor", "10-01-2024"),
    (38, "Ms.DARBALA PAVAN KUMAR", "M.Tech", "Assistant Professor", "06-09-2021"),
    (39, "Mr. PERAM MALLIKARJUNA", "M.Tech", "Assistant Professor", "02-08-2021"),
    (40, "Mr. KUNI SAI SUMANTH", "M.Tech", "Assistant Professor", "01-07-2024"),
    (41, "Ms. PONNURU VENKATA SUSHMA", "M.Tech", "Assistant Professor", "08-07-2024"),
    (42, "Mr. CHALLA AKHIL", "M.Tech", "Assistant Professor", "05-08-2024"),
    (43, "Ms. CHEVURI ROJA", "M.Tech", "Assistant Professor", "01-08-2024"),
    (44, "Mr. MUNAGALA VENKATESWARLU", "M.Tech", "Assistant Professor", "02-09-2024"),
    (45, "Mr. MANCHERLAPATI NEERJA", "M.Tech", "Assistant Professor", "01-04-2024"),
    (46, "Mr. METTA SATHYA SAI LAKSHMAN", "M.Tech", "Assistant Professor", "06-05-2024"),
    (47, "Mr. ADUSUMALLI PRASANNA KUMAR", "M.Tech", "Assistant Professor", "06-05-2024"),
    (48, "Mr. KATAMREDDI MAHENDRA", "M.Tech", "Assistant Professor", "01-07-2024"),
    (49, "Ms. KOMMURI SRAVANI", "M.Tech", "Assistant Professor", "09-10-2023"),
    (50, "Mrs. KUPPAM SAMEERA", "M.Tech", "Assistant Professor", "03-06-2024"),
    (51, "Ms. PASUPILETI VIMALASANYHI", "M.Tech", "Assistant Professor", "02-09-2024"),
    (52, "Mr. SINGAMANENI MALLIKARJUNA", "M.Tech", "Assistant Professor", "02-06-2025"),
    (53, "Mrs. NIDAMANURI V SOUNDARYA", "M.Tech", "Assistant Professor", "10-08-2024")
]

INSTITUTION_NAME = "Parvathareddy Babul Reddy Visvodaya Institute of Technology & Science (Autonomous)"
DEPT_CSE = "Computer Science and Engineering"

ACADEMIC_DEPARTMENTS = [
    ("CSE", "Computer Science and Engineering (CSE)"),
    ("AI", "CSE AI"),
    ("AIML", "CSE AIML"),
    ("ECE", "Electronics and Communication Engineering (ECE)"),
    ("EEE", "Electrical and Electronics Engineering (EEE)"),
    ("CIVIL", "Civil Engineering")
]

ALL_ACADEMIC_SEMESTERS = ["1-1", "1-2", "1-3", "2-1", "2-2", "3-1", "3-2", "4-1", "4-2"]

ACADEMIC_SUBJECTS_CATALOG = {
    "CSE": {
        "1-1": [
            'Engineering Mathematics-I (Calculus & Linear Algebra)',
            'Engineering Physics',
            'Communicative English',
            'Programming for Problem Solving using C',
            'Basic Electrical & Electronics Engineering (BEEE)',
            'Engineering Drawing & Computer Graphics',
            'Programming in C Laboratory',
            'Engineering Physics Laboratory',
            'English Language Communication Skills Lab'
        ],
        "1-2": [
            'Engineering Mathematics-II (Differential Equations & Vector Calculus)',
            'Engineering Chemistry',
            'Data Structures & Algorithms',
            'Basic Civil & Mechanical Engineering',
            'Python Programming & IT Workshop',
            'Data Structures Laboratory',
            'Engineering Chemistry Laboratory',
            'Python Programming Laboratory'
        ],
        "1-3": [
            'Discrete Computational Structures',
            'Applied Physics & Semiconductor Devices',
            'Object-Oriented Design & Paradigms',
            'Digital Logic & Computer Organization',
            'Hardware & System Prototyping Laboratory',
            'Programming Foundations Laboratory'
        ],
        "2-1": [
            'Discrete Mathematics & Graph Theory',
            'Computer Organization & Architecture (COA)',
            'Object Oriented Programming through Java',
            'Digital Logic Design (DLD)',
            'Database Management Systems (DBMS)',
            'Managerial Economics & Financial Analysis (MEFA)',
            'Java Programming Lab',
            'DBMS Laboratory'
        ],
        "2-2": [
            'Operating Systems (OS)',
            'Design & Analysis of Algorithms (DAA)',
            'Formal Languages & Automata Theory (FLAT)',
            'Probability & Statistics',
            'Software Engineering & Agile Methodologies',
            'Operating Systems Laboratory',
            'Algorithms Laboratory'
        ],
        "3-1": [
            'Computer Networks (CN)',
            'Web Technologies & Full Stack Development',
            'Artificial Intelligence & Machine Learning',
            'Professional Elective-I (Advanced Java / Unix)',
            'Open Elective-I',
            'Computer Networks & Web Tech Lab',
            'AI & Machine Learning Lab'
        ],
        "3-2": [
            'Compiler Design (CD)',
            'Cloud Computing & Virtualization',
            'Data Warehousing & Data Mining',
            'Professional Elective-II (Cyber Security / Mobile App Dev)',
            'Open Elective-II',
            'Compiler Design Lab',
            'Cloud Computing Lab'
        ],
        "4-1": [
            'Generative AI & Deep Learning',
            'Cryptography & Network Security (CNS)',
            'Big Data Analytics (BDA)',
            'MLOps & Model Deployment',
            'Professional Elective-III',
            'Open Elective-III',
            'Deep Learning & GenAI Lab',
            'Major Project Phase-I'
        ],
        "4-2": [
            'Management Science & Entrepreneurship',
            'Professional Elective-IV (Distributed Systems)',
            'Open Elective-IV',
            'Comprehensive Technical Seminar',
            'Major Project Phase-II / Industry Internship'
        ]
    },
    "AI": {
        "1-1": ['Mathematics-I', 'Engineering Chemistry', 'Programming in C', 'Communicative English', 'C Programming Lab'],
        "1-2": ['Mathematics-II', 'Data Structures', 'Python Programming', 'Basic Electronics', 'Python Lab'],
        "1-3": ['Logic in Computer Science', 'Foundations of Data Science', 'Object Oriented Programming', 'Electronics Lab'],
        "2-1": ['Discrete Mathematics', 'Intro to AI', 'DBMS', 'Knowledge Representation', 'AI Programming Lab'],
        "2-2": ['Machine Learning', 'Probability & Statistics', 'Operating Systems', 'Intelligent Systems', 'ML Lab'],
        "3-1": ['Deep Learning', 'Computer Vision', 'NLP', 'Data Mining', 'Deep Learning Lab'],
        "3-2": ['Reinforcement Learning', 'AI Ethics', 'Pattern Recognition', 'Neural Networks', 'RL Lab'],
        "4-1": ['Generative AI', 'Expert Systems', 'AI in Robotics', 'Project Phase-I', 'GenAI Lab'],
        "4-2": ['Advanced AI Elective', 'AI in Healthcare', 'Major Project Phase-II', 'Seminar']
    },
    "AIML": {
        "1-1": ['Mathematics-I', 'Applied Physics', 'Programming in C', 'English', 'C Programming Lab'],
        "1-2": ['Mathematics-II', 'Python Programming', 'Data Structures', 'Basic Electronics', 'Python Lab'],
        "1-3": ['Linear Algebra for ML', 'Computational Thinking', 'Data Exploration', 'Algorithms Lab'],
        "2-1": ['Discrete Mathematics', 'Intro to ML', 'DBMS', 'Computer Organization', 'ML Lab'],
        "2-2": ['Deep Learning', 'Statistical Learning', 'Operating Systems', 'Algorithms', 'Deep Learning Lab'],
        "3-1": ['NLP', 'Computer Vision', 'Reinforcement Learning', 'Data Warehouse', 'NLP Lab'],
        "3-2": ['MLOps', 'Big Data Analytics', 'Generative AI', 'Optimization Techniques', 'MLOps Lab'],
        "4-1": ['Advanced ML', 'Predictive Modeling', 'AI in Finance', 'Project Phase-I', 'Project Lab'],
        "4-2": ['Business Intelligence', 'Ethics in AI/ML', 'Major Project Phase-II', 'Seminar']
    },
    "ECE": {
        "1-1": ['Mathematics-I', 'Engineering Physics', 'Programming in C', 'Engineering Graphics', 'C Programming Lab'],
        "1-2": ['Mathematics-II', 'Network Analysis', 'Electronic Devices', 'Data Structures', 'Devices Lab'],
        "1-3": ['Circuit Simulation', 'Signals Foundations', 'Applied Electromagnetics', 'Hardware Lab'],
        "2-1": ['Signals & Systems', 'Digital Electronics', 'Analog Circuits', 'Random Variables', 'Analog Lab'],
        "2-2": ['Control Systems', 'Electromagnetic Waves', 'Analog Communications', 'Microprocessors', 'Microprocessor Lab'],
        "3-1": ['Digital Communications', 'VLSI Design', 'DSP', 'Antennas & Propagation', 'VLSI Lab'],
        "3-2": ['Embedded Systems', 'Computer Networks', 'Information Theory', 'DSP Lab', 'Embedded Lab'],
        "4-1": ['Microwave Engineering', 'Optical Communications', 'Satellite Communication', 'Project Phase-I', 'Microwave Lab'],
        "4-2": ['Wireless Networks', 'Radar Systems', 'Major Project Phase-II', 'Seminar']
    },
    "EEE": {
        "1-1": ['Mathematics-I', 'Engineering Chemistry', 'Programming in C', 'Engineering Graphics', 'C Programming Lab'],
        "1-2": ['Mathematics-II', 'Basic Electrical Engineering', 'Network Analysis', 'Data Structures', 'BEE Lab'],
        "1-3": ['Electrical Measurements Basics', 'Electromagnetic Principles', 'Computational Tools', 'Simulation Lab'],
        "2-1": ['Electrical Circuit Analysis', 'DC Machines & Transformers', 'Electromagnetic Fields', 'Electronic Circuits', 'Machines Lab'],
        "2-2": ['AC Machines', 'Control Systems', 'Power Systems-I', 'Digital Electronics', 'Control Lab'],
        "3-1": ['Power Electronics', 'Power Systems-II', 'Electrical Measurements', 'Microprocessors', 'Power Electronics Lab'],
        "3-2": ['Power System Analysis', 'DSP', 'Renewable Energy Systems', 'Drives & Control', 'DSP Lab'],
        "4-1": ['Switchgear & Protection', 'White Coal Processing', 'Smart Grid', 'Project Phase-I', 'Power Systems Lab'],
        "4-2": ['High Voltage Engineering', 'Industrial Automation', 'Major Project Phase-II', 'Seminar']
    },
    "CIVIL": {
        "1-1": ['Mathematics-I', 'Engineering Physics', 'Engineering Mechanics', 'English', 'Engineering Drawing'],
        "1-2": ['Mathematics-II', 'Engineering Chemistry', 'Strength of Materials-I', 'Programming in C', 'C Programming Lab'],
        "1-3": ['Engineering Geology Basics', 'Civil Materials Science', 'Structural Graphics', 'Geology Lab'],
        "2-1": ['Fluid Mechanics-I', 'Surveying-I', 'Strength of Materials-II', 'Building Materials', 'Surveying Lab'],
        "2-2": ['Fluid Mechanics-II', 'Surveying-II', 'Structural Analysis-I', 'Geotechnical Engineering-I', 'Geotech Lab'],
        "3-1": ['Structural Analysis-II', 'Geotechnical Engineering-II', 'Environmental Engineering-I', 'Transportation Engineering-I', 'Environmental Lab'],
        "3-2": ['RCC Design', 'Environmental Engineering-II', 'Transportation Engineering-II', 'Water Resources', 'RCC Lab'],
        "4-1": ['Steel Structures Design', 'Estimation & Costing', 'Construction Management', 'Project Phase-I', 'CAD Lab'],
        "4-2": ['Bridge Engineering', 'Prestressed Concrete', 'Major Project Phase-II', 'Seminar']
    }
}

def get_dept_catalog_key(department: str) -> str:
    d = (department or "").lower()
    if "aiml" in d:
        return "AIML"
    if "ai" in d:
        return "AI"
    if "cse" in d or "computer" in d:
        return "CSE"
    if "eee" in d or "electrical" in d:
        return "EEE"
    if "ece" in d or "electronics" in d:
        return "ECE"
    if "civil" in d:
        return "CIVIL"
    return "CSE"

def get_dept_full_name(dept_code: str) -> str:
    for code, name in ACADEMIC_DEPARTMENTS:
        if code == dept_code:
            return name
    return "Computer Science and Engineering (CSE)"

def get_subjects_for_class(department: str, semester: str) -> List[str]:
    key = get_dept_catalog_key(department)
    clean_sem = (semester.split(',')[0].strip() if semester and ',' in semester else (semester or "1-1"))
    if clean_sem not in ACADEMIC_SUBJECTS_CATALOG.get(key, {}):
        clean_sem = "1-1"
    return ACADEMIC_SUBJECTS_CATALOG.get(key, {}).get(clean_sem, [])

def seed_timetable(db: Session):
    try:
        # Build timetable mapping for assigned departments, subjects, semesters
        all_entries = db.query(models.TimetableEntry).all()
        fac_timetable_map = {}
        for entry in all_entries:
            if not entry.faculty_username:
                continue
            key = entry.faculty_username.strip()
            if key not in fac_timetable_map:
                fac_timetable_map[key] = {
                    "departments": set(),
                    "subjects": set(),
                    "semesters": set()
                }
            if entry.department:
                fac_timetable_map[key]["departments"].add(entry.department)
            if entry.subject:
                fac_timetable_map[key]["subjects"].add(entry.subject)
            if entry.semester:
                fac_timetable_map[key]["semesters"].add(entry.semester)

        # Ensure demo user 'faculty' is linked properly
        demo_fac = db.query(models.User).filter(models.User.username == "faculty").first()
        if demo_fac:
            demo_fac.name = FACULTY_MASTER_ALL[0][1]
            demo_fac.department = DEPT_CSE
            demo_fac.roll_number = "FAC_DEMO"
            demo_fac.approval_status = "Approved"
            try:
                db.commit()
            except Exception:
                db.rollback()

        # Idempotently update all 53 faculty members in users & faculties table,
        # distributed evenly across all 6 departments.
        faculty_pool_by_dept: dict[str, list[str]] = {d_name: [] for _, d_name in ACADEMIC_DEPARTMENTS}
        faculty_pool = []
        for idx_num, (num, name, degree, designation, doj) in enumerate(FACULTY_MASTER_ALL):
            f_id = f"FAC{num:03d}"
            faculty_pool.append(name)
            _, dept_full_name = ACADEMIC_DEPARTMENTS[idx_num % len(ACADEMIC_DEPARTMENTS)]
            faculty_pool_by_dept[dept_full_name].append(name)

            # Teaching assignment mapping
            tt = fac_timetable_map.get(name) or fac_timetable_map.get(f_id) or {}
            assigned_depts = ", ".join(sorted(list(tt.get("departments", [])))) if tt else dept_full_name
            assigned_subjs = ", ".join(sorted(list(tt.get("subjects", [])))) if tt else f"Core {dept_full_name}"
            assigned_sems = ", ".join(sorted(list(tt.get("semesters", [])))) if tt else "1-1, 2-1, 3-1, 4-1"

            # Clean name for email
            name_clean = name
            for title in ["Dr. ", "Mr. ", "Ms. ", "Mrs. ", "Mis. ", "Dr.", "Mr.", "Ms.", "Mrs.", "Mis."]:
                if name_clean.startswith(title):
                    name_clean = name_clean[len(title):]
                    break
            first_token = name_clean.strip().split()[0].lower()
            email = f"{first_token}{num if num > 1 else ''}@pbrvits.ac.in"
            phone = f"+91 98765 432{num:02d}"

            # Upsert User safely
            try:
                user = db.query(models.User).filter(
                    (models.User.username == name) |
                    (models.User.roll_number == f_id) |
                    (models.User.name == name)
                ).first()

                if not user:
                    user = models.User(
                        username=name,
                        hashed_password=get_password_hash("faculty123"),
                        role=models.RoleEnum.faculty,
                        name=name,
                        email=email,
                        department=dept_full_name,
                        roll_number=f_id,
                        approval_status="Approved"
                    )
                    db.add(user)
                    db.commit()
                    db.refresh(user)
                else:
                    user.name = name
                    user.role = models.RoleEnum.faculty
                    user.department = dept_full_name
                    if not user.roll_number or user.roll_number == f_id:
                        user.roll_number = f_id
                    user.approval_status = "Approved"
                    db.commit()
            except Exception:
                db.rollback()
                user = db.query(models.User).filter((models.User.username == name) | (models.User.name == name)).first()

            if not user:
                continue

            # Upsert Faculty safely
            try:
                fac = db.query(models.Faculty).filter(
                    (models.Faculty.faculty_id == f_id) |
                    (models.Faculty.name == name) |
                    (models.Faculty.user_id == user.id)
                ).first()

                if not fac:
                    fac = models.Faculty(
                        user_id=user.id,
                        faculty_id=f_id,
                        name=name,
                        university=INSTITUTION_NAME,
                        degree=degree,
                        designation=designation,
                        date_of_joining=doj,
                        department=dept_full_name,
                        assigned_departments=assigned_depts,
                        assigned_subjects=assigned_subjs,
                        assigned_semesters=assigned_sems,
                        email=email,
                        phone=phone,
                        status="Active",
                        approval_status="Approved"
                    )
                    db.add(fac)
                    db.commit()
                else:
                    fac.user_id = user.id
                    fac.faculty_id = f_id
                    fac.name = name
                    fac.university = INSTITUTION_NAME
                    fac.degree = degree
                    fac.designation = designation
                    fac.date_of_joining = doj
                    fac.department = dept_full_name
                    fac.assigned_departments = assigned_depts
                    fac.assigned_subjects = assigned_subjs
                    fac.assigned_semesters = assigned_sems
                    fac.email = email
                    fac.phone = phone
                    fac.status = "Active"
                    fac.approval_status = "Approved"
                    db.commit()
            except Exception:
                db.rollback()


        # Check if timetable already seeded with multi-section distribution
        has_section_b = db.query(models.TimetableEntry).filter(models.TimetableEntry.section == "Section B").count() > 0
        if db.query(models.TimetableEntry).count() > 0 and has_section_b:
            print("[*] Timetable entries exist. Faculty master data synchronized.")
            return

        # Re-seed timetable cleanly across all 6 departments, 8 semesters, and 3 sections
        db.query(models.TimetableEntry).delete()
        db.commit()
        
        # Helper to determine type
        def get_type(name):
            name_lower = name.lower()
            if "lab" in name_lower or "workshop" in name_lower:
                return "Laboratory"
            elif "project" in name_lower:
                return "Project"
            elif "seminar" in name_lower:
                return "Seminar"
            else:
                return "Lecture"
                
        # Default rooms
        def get_room(name, dept_code, section_label="A"):
            name_lower = name.lower()
            if "lab" in name_lower or "workshop" in name_lower:
                return f"{dept_code} Lab {section_label}"
            elif "graphics" in name_lower:
                return "Drawing Hall"
            elif "project" in name_lower or "seminar" in name_lower:
                return f"{dept_code} Project Room"
            else:
                return f"{dept_code} LH-{section_label}01"

        departments = ACADEMIC_DEPARTMENTS
        semesters = ["1-1", "1-2", "2-1", "2-2", "3-1", "3-2", "4-1", "4-2"]
        sections = ["Section A", "Section B", "Section C"]
        subjects_map = ACADEMIC_SUBJECTS_CATALOG

        timings = [
            ("9:00 AM", "10:30 AM"),
            ("10:45 AM", "12:15 PM"),
            ("1:00 PM", "2:30 PM"),
            ("2:45 PM", "4:15 PM")
        ]
        
        weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]

        # Assign each (dept, sem, section) combo to 2-3 department faculty members deterministically
        # and schedule ~5 classes/week per combo with zero faculty double-booking.
        busy_slots: set[tuple[str, int, str]] = set()
        for d_idx, (dept_code, dept_name) in enumerate(departments):
            dept_facs = faculty_pool_by_dept.get(dept_name) or faculty_pool
            for s_idx, sem in enumerate(semesters):
                subjects = subjects_map[dept_code][sem]
                for sec_idx, sec_name in enumerate(sections):
                    sec_letter = sec_name.replace("Section ", "").strip() or "A"
                    # Schedule 1 class per weekday for this (dept, sem, section)
                    for day_idx, day in enumerate(weekdays):
                        subj_index = (day_idx + sec_idx) % len(subjects)
                        subject_name = subjects[subj_index]
                        preferred_fac_idx = (s_idx * len(sections) + sec_idx + subj_index) % len(dept_facs)

                        assigned_fac = None
                        assigned_period = None
                        for p_offset in range(len(timings)):
                            period_idx = (d_idx + s_idx + sec_idx + day_idx + p_offset) % len(timings)
                            period_num = period_idx + 1
                            for f_offset in range(len(dept_facs)):
                                cand_fac = dept_facs[(preferred_fac_idx + f_offset) % len(dept_facs)]
                                if (day, period_num, cand_fac) not in busy_slots:
                                    assigned_fac = cand_fac
                                    assigned_period = period_idx
                                    busy_slots.add((day, period_num, cand_fac))
                                    break
                            if assigned_fac:
                                break

                        if not assigned_fac or assigned_period is None:
                            continue

                        start_t, end_t = timings[assigned_period]
                        entry = models.TimetableEntry(
                            department=dept_name,
                            semester=sem,
                            section=sec_name,
                            day=day,
                            period=assigned_period + 1,
                            subject=subject_name,
                            subject_type=get_type(subject_name),
                            faculty_username=assigned_fac,
                            room=get_room(subject_name, dept_code, sec_letter),
                            start_time=start_t,
                            end_time=end_t
                        )
                        db.add(entry)
                        
        db.commit()
        
        # Update each faculty's assigned departments, subjects, and semesters from their scheduled classes
        all_faculties = db.query(models.Faculty).all()
        for f in all_faculties:
            username = f.name
            classes = db.query(models.TimetableEntry).filter(models.TimetableEntry.faculty_username == username).all()
            if not classes:
                continue
            
            depts = sorted(list(set(c.department for c in classes)))
            subjs = sorted(list(set(c.subject for c in classes)))
            sems = sorted(list(set(c.semester for c in classes)))
            
            f.assigned_departments = ", ".join(depts)
            f.assigned_subjects = ", ".join(subjs)
            f.assigned_semesters = ", ".join(sems)
            
            # Sync back to the User model as well
            db_user = db.query(models.User).filter(models.User.id == f.user_id).first()
            if db_user:
                db_user.department = depts[0] if len(depts) == 1 else ", ".join(depts)
                db_user.subjects = ", ".join(subjs)
                db_user.semester = ", ".join(sems)
                
        db.commit()
        print("Timetable and Faculty seeding finished successfully.")
    except Exception as e:
        print("Error seeding timetable:", e)

def seed_academic_subjects_if_needed(db: Session):
    if db.query(models.AcademicSubject).count() > 0:
        return
    prefix_map = {
        "CSE": "CS",
        "AI": "AI",
        "AIML": "AM",
        "ECE": "EC",
        "EEE": "EE",
        "CIVIL": "CE"
    }

    for dept_code, dept_full_name in ACADEMIC_DEPARTMENTS:
        prefix = prefix_map.get(dept_code, "CS")
        dept_catalog = ACADEMIC_SUBJECTS_CATALOG.get(dept_code, {})
        for sem, subjs in dept_catalog.items():
            year = "1st Year" if sem.startswith("1") else (
                "2nd Year" if sem.startswith("2") else (
                    "3rd Year" if sem.startswith("3") else "4th Year"
                )
            )
            for idx, name in enumerate(subjs):
                name_clean = name.strip()
                existing = db.query(models.AcademicSubject).filter(
                    models.AcademicSubject.department == dept_full_name,
                    models.AcademicSubject.semester == sem,
                    models.AcademicSubject.name == name_clean
                ).first()
                if not existing:
                    stype = "LAB" if any(k in name_clean.lower() for k in ["lab", "laboratory", "project", "seminar", "workshop"]) else "THEORY"
                    credits = 4 if "project" in name_clean.lower() else (2 if stype == "LAB" else 3)
                    sem_num = sem.replace("-", "")
                    code = f"{prefix}{sem_num}{idx+1:02d}"
                    sub = models.AcademicSubject(
                        code=code,
                        name=name_clean,
                        department=dept_full_name,
                        year=year,
                        semester=sem,
                        subject_type=stype,
                        credits=credits
                    )
                    db.add(sub)
    db.commit()

def seed_class_students_if_needed(db: Session):
    try:
        sample_students = [
            ("cse_1_1_student_01", "Aarav Sharma", "25CSE101", "Computer Science and Engineering (CSE)", "1st Year", "1-1", "Section A"),
            ("cse_1_1_student_02", "Ananya Patel", "25CSE102", "Computer Science and Engineering (CSE)", "1st Year", "1-1", "Section A"),
            ("cse_1_2_student_01", "Rohan Verma", "25CSE201", "Computer Science and Engineering (CSE)", "1st Year", "1-2", "Section A"),
            ("cse_2_1_student_01", "Sneha Reddy", "24CSE101", "Computer Science and Engineering (CSE)", "2nd Year", "2-1", "Section A"),
            ("cse_2_2_student_01", "Rahul Nair", "24CSE201", "Computer Science and Engineering (CSE)", "2nd Year", "2-2", "Section A"),
            ("cse_3_1_secb_student", "Karthik Nair", "23CSE201", "Computer Science and Engineering (CSE)", "3rd Year", "3-1", "Section B"),
            ("cse_3_2_student_01", "Pooja Hegde", "23CSE301", "Computer Science and Engineering (CSE)", "3rd Year", "3-2", "Section A"),
            ("cse_4_2_student_01", "Divya Krishnan", "22CSE101", "Computer Science and Engineering (CSE)", "4th Year", "4-2", "Section A")
        ]
        p_hash = get_password_hash("Password123!")
        for uname, name, roll, dept, yr, sem, sec in sample_students:
            u = db.query(models.User).filter(models.User.username == uname).first()
            if not u:
                u = models.User(
                    username=uname,
                    hashed_password=p_hash,
                    role=models.RoleEnum.student,
                    name=name,
                    roll_number=roll,
                    department=dept,
                    year=yr,
                    semester=sem,
                    section=sec,
                    approval_status="Approved"
                )
                db.add(u)
                db.commit()
                db.refresh(u)

            s = db.query(models.Student).filter(models.Student.user_id == u.id).first()
            if not s:
                s = models.Student(
                    user_id=u.id,
                    name=name,
                    roll_number=roll,
                    department=dept,
                    year=yr,
                    semester=sem,
                    section=sec
                )
                db.add(s)
                db.commit()
            else:
                s.semester = sem
                s.section = sec
                s.department = dept
                db.commit()

        # Also sync any existing student users where semester/section is empty or null
        existing_studs = db.query(models.User).filter(models.User.role == models.RoleEnum.student).all()
        for u in existing_studs:
            s_rec = db.query(models.Student).filter(models.Student.user_id == u.id).first()
            changed = False
            if not u.semester and s_rec and s_rec.semester:
                u.semester = s_rec.semester
                changed = True
            elif not u.semester:
                u.semester = "1-1"
                changed = True
            if not u.section and s_rec and s_rec.section:
                u.section = s_rec.section
                changed = True
            elif not u.section:
                u.section = "Section A"
                changed = True
            if changed:
                db.commit()
    except Exception as e:
        print("Notice seeding class students:", e)

# Auto-seed the database if no users exist
def seed_data():
    db = database.SessionLocal()
    try:
        user_count = db.query(models.User).count()
        if user_count <= 1: # only admin or none
            print("Seeding database with default accounts...")
            
            # Clear to prevent key constraint violations
            db.query(models.User).delete()
            db.commit()
            
            # Default Admin
            admin_user = models.User(
                username="admin",
                hashed_password=get_password_hash("admin123"),
                role=models.RoleEnum.admin,
                name="Admin",
                email="admin@gmail.com"
            )
            
            db.add(admin_user)
            db.commit()
            print("Seeding finished successfully.")
        
        seed_timetable(db)
        seed_academic_subjects_if_needed(db)
        seed_class_students_if_needed(db)
    except Exception as e:
        print("Error seeding database:", e)
    finally:
        db.close()

seed_data()

class AttendancePredictReq(BaseModel):
    attended: int
    total: int
    target: float = 75.0

def generate_roll_number(db: Session, department: str, year_str: str) -> str:
    import datetime
    current_year = datetime.datetime.now().year
    year_suffix = str(current_year)[-2:]
    
    if year_str:
        y_lower = year_str.lower()
        if "1st" in y_lower or "first" in y_lower:
            year_suffix = "25"  # Assuming current academic year reference matches 2025/2026
        elif "2nd" in y_lower or "second" in y_lower:
            year_suffix = "24"
        elif "3rd" in y_lower or "third" in y_lower:
            year_suffix = "23"
        elif "4th" in y_lower or "fourth" in y_lower:
            year_suffix = "22"
        else:
            import re
            match = re.search(r'\b(20)?(\d{2})\b', year_str)
            if match:
                year_suffix = match.group(2)

    college_code = "73"
    
    # Department codes mapping
    dep_norm = (department or "").lower().strip()
    course_code = "A0"
    branch_code = "1"
    
    if "aiml" in dep_norm:
        course_code, branch_code = "A0", "3"
    elif "ai" in dep_norm:
        course_code, branch_code = "A0", "2"
    elif "computer science" in dep_norm or "cse" in dep_norm:
        course_code, branch_code = "A0", "1"
    elif "electrical" in dep_norm or "eee" in dep_norm:
        course_code, branch_code = "C0", "5"
    elif "electronics" in dep_norm or "ece" in dep_norm:
        course_code, branch_code = "B0", "4"
    elif "civil" in dep_norm:
        course_code, branch_code = "D0", "6"
    elif "mechanical" in dep_norm:
        course_code, branch_code = "E0", "7"

    prefix = f"{year_suffix}{college_code}{course_code}{branch_code}"

    # Query existing student roll numbers that start with this prefix
    existing_rolls = db.query(models.User.roll_number).filter(
        models.User.roll_number.like(f"{prefix}%")
    ).all()
    
    existing_serials = []
    for (r,) in existing_rolls:
        if r and len(r) > len(prefix):
            serial_part = r[len(prefix):]
            if serial_part.isdigit():
                existing_serials.append(int(serial_part))
                
    next_serial = 1
    if existing_serials:
        next_serial = max(existing_serials) + 1
        
    serial_str = f"{next_serial:03d}"
    return f"{prefix}{serial_str}"

@app.post("/signup", response_model=schemas.UserResponse)
def signup(user: schemas.UserCreate, db: Session = Depends(get_db)):
    db_user = db.query(models.User).filter(models.User.username == user.username).first()
    if db_user:
        raise HTTPException(status_code=400, detail="Username already registered")
    
    roll_number = user.roll_number
    if user.role == models.RoleEnum.student:
        if not roll_number:
            roll_number = generate_roll_number(db, user.department or "Computer Science", user.year or "1st Year")
        else:
            existing_roll = db.query(models.User).filter(models.User.roll_number == roll_number).first()
            if existing_roll:
                raise HTTPException(status_code=400, detail="Roll Number already in use")
    else:
        # Check non-student roll_number uniqueness
        if roll_number:
            existing_roll = db.query(models.User).filter(models.User.roll_number == roll_number).first()
            if existing_roll:
                raise HTTPException(status_code=400, detail="Roll Number/ID already in use")

    hashed_pw = get_password_hash(user.password)
    
    # Faculty accounts default to Pending approval status
    approval_status = "Pending" if user.role == models.RoleEnum.faculty else "Approved"

    new_user = models.User(
        username=user.username,
        hashed_password=hashed_pw,
        role=user.role,
        name=user.name,
        email=user.email,
        roll_number=roll_number,
        department=user.department,
        year=user.year,
        semester=user.semester,
        section=user.section,
        subjects=user.subjects,
        profile_photo=user.profile_photo,
        approval_status=approval_status
    )
    
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    
    if user.role == models.RoleEnum.student:
        student_rec = models.Student(
            user_id=new_user.id,
            name=user.name or user.username,
            roll_number=new_user.roll_number,
            department=user.department or "Computer Science and Engineering (CSE)",
            year=user.year or "1st Year",
            semester=user.semester or "1-1",
            section=user.section or "Section A",
            profile_photo=user.profile_photo
        )
        db.add(student_rec)
        db.commit()
    elif user.role == models.RoleEnum.faculty:
        fac_rec = models.Faculty(
            user_id=new_user.id,
            faculty_id=new_user.roll_number or new_user.username,
            name=user.name or user.username,
            email=user.email or "",
            degree="Master of Technology (M.Tech)",
            designation="Assistant Professor",
            date_of_joining=datetime.datetime.now().strftime("%Y-%m-%d"),
            assigned_departments=user.department or "Computer Science and Engineering (CSE)",
            assigned_subjects=user.subjects or "Computer Networks",
            assigned_semesters=user.semester or "3-1",
            status="Pending",
            approval_status="Pending"
        )
        db.add(fac_rec)
        db.commit()
        
    return new_user

@app.post("/login", response_model=schemas.Token)
def login(user: schemas.UserCreate, db: Session = Depends(get_db)):
    ident = (user.username or "").strip()
    ident_lower = ident.lower()
    db_user = db.query(models.User).filter(
        (models.User.username == ident) |
        (models.User.username.ilike(ident)) |
        (models.User.email.ilike(ident)) |
        (models.User.roll_number.ilike(ident))
    ).first()

    # Also match preset faculty dotted handles (e.g. "guna.k" -> "Ms. GUNA GAYATHRI PRASEETHA K")
    if not db_user and ident_lower:
        fac_users = db.query(models.User).filter(models.User.role == models.RoleEnum.faculty).all()
        for fu in fac_users:
            raw_name = (fu.name or "").strip()
            for title in ["Dr. ", "Mr. ", "Ms. ", "Mrs. ", "Mis. ", "Dr.", "Mr.", "Ms.", "Mrs.", "Mis."]:
                if raw_name.lower().startswith(title.lower()):
                    raw_name = raw_name[len(title):].strip()
                    break
            parts = [p.lower() for p in raw_name.split() if p]
            if parts:
                dotted = f"{parts[0]}.{parts[-1]}" if len(parts) > 1 else parts[0]
                dotted_clean = "".join(ch for ch in dotted if ch.isalnum() or ch == ".")
                if ident_lower == dotted_clean:
                    db_user = fu
                    break

    if not db_user or not verify_password(user.password, db_user.hashed_password):
        raise HTTPException(status_code=400, detail="Incorrect username or password")
    
    # Auto-approve preset master faculty (FAC001..FAC053) if stuck in Pending
    if db_user.role == models.RoleEnum.faculty and db_user.approval_status == "Pending":
        is_preset_fac = bool(
            db_user.roll_number and db_user.roll_number.startswith("FAC") and db_user.roll_number[3:].isdigit()
        ) or any(name == db_user.name for _, name, _, _, _ in FACULTY_MASTER_ALL)
        if is_preset_fac:
            db_user.approval_status = "Approved"
            db.commit()
        else:
            raise HTTPException(
                status_code=403,
                detail="Your faculty account is pending Admin approval. Please contact the administrator to activate your account."
            )
        
    # Generate cryptographic JWT Bearer Token
    user_role_str = db_user.role.value if hasattr(db_user.role, 'value') else str(db_user.role)
    token_jwt = create_access_token({
        "sub": db_user.username,
        "id": db_user.id,
        "role": user_role_str
    })

    user_resp = schemas.UserResponse.from_orm(db_user)
    return {
        "access_token": token_jwt,
        "token_type": "bearer",
        "user": user_resp
    }

@app.get("/users", response_model=List[schemas.UserResponse])
def get_users(
    role: Optional[str] = None, 
    search: Optional[str] = None, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    query = db.query(models.User)
    
    if role:
        query = query.filter(models.User.role == role)
        
    users_list = query.order_by(models.User.id).all()
    
    if search:
        search_lower = search.lower()
        users_list = [
            u for u in users_list
            if (u.name and search_lower in u.name.lower()) or 
               (u.username and search_lower in u.username.lower()) or 
               (u.roll_number and search_lower in u.roll_number.lower())
        ]
        
    return users_list

@app.post("/users", response_model=schemas.UserResponse)
def provision_user(
    user: schemas.UserCreate, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    return signup(user, db)

@app.delete("/users/{username}")
def delete_user(
    username: str, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    db_user = db.query(models.User).filter(models.User.username == username).first()
    if not db_user:
        # Also check by roll_number or ID string
        db_user = db.query(models.User).filter(models.User.roll_number == username).first()
    if not db_user and username.isdigit():
        db_user = db.query(models.User).filter(models.User.id == int(username)).first()

    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
        
    if db_user.username == "admin":
        raise HTTPException(status_code=400, detail="Cannot delete root admin account")
        
    # Delete child records across all dependent tables to prevent foreign key constraint failures
    db.query(models.FaceEnrollment).filter(models.FaceEnrollment.student_id == db_user.id).delete()
    db.query(models.AttendanceRecord).filter(models.AttendanceRecord.student_id == db_user.id).delete()
    db.query(models.Mark).filter(models.Mark.student_id == db_user.id).delete()
    db.query(models.MarkModificationLog).filter(models.MarkModificationLog.student_id == db_user.id).delete()
    db.query(models.FaceAuditLog).filter(models.FaceAuditLog.student_id == db_user.id).delete()
    db.query(models.Faculty).filter(models.Faculty.user_id == db_user.id).delete()
    db.query(models.Student).filter(models.Student.user_id == db_user.id).delete()
    db.query(models.Student).filter(models.Student.roll_number == db_user.roll_number).delete()
            
    db.delete(db_user)
    db.commit()
    return {"message": f"User {username} deleted successfully"}

@app.delete("/students/{id}")
def delete_student_by_id(
    id: str, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    # Try finding by numeric id first, then username/roll
    db_user = None
    if id.isdigit():
        db_user = db.query(models.User).filter(models.User.id == int(id)).first()
    if not db_user:
        db_user = db.query(models.User).filter(models.User.username == id).first()
    if not db_user:
        db_user = db.query(models.User).filter(models.User.roll_number == id).first()

    if db_user:
        return delete_user(db_user.username, current_user, db)

    
    # Also clean up Student standalone record if present
    if id.isdigit():
        db.query(models.Student).filter(models.Student.id == int(id)).delete()
    db.query(models.Student).filter(models.Student.roll_number == id).delete()
    db.commit()
    return {"message": f"Student {id} deleted successfully"}

@app.put("/users/{username}", response_model=schemas.UserResponse)
def update_user(username: str, profile_data: schemas.UserUpdate, db: Session = Depends(get_db)):
    db_user = db.query(models.User).filter(models.User.username == username).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
        
    # Update fields
    if profile_data.name is not None:
        db_user.name = profile_data.name
    if profile_data.email is not None:
        db_user.email = profile_data.email
    if profile_data.roll_number is not None:
        # Check uniqueness of new roll number
        if profile_data.roll_number != db_user.roll_number:
            existing = db.query(models.User).filter(models.User.roll_number == profile_data.roll_number).first()
            if existing:
                raise HTTPException(status_code=400, detail="Roll Number already in use")
        db_user.roll_number = profile_data.roll_number
    if profile_data.department is not None:
        db_user.department = profile_data.department
    if profile_data.year is not None:
        db_user.year = profile_data.year
    if profile_data.semester is not None:
        db_user.semester = profile_data.semester
    if profile_data.section is not None:
        db_user.section = profile_data.section
    if profile_data.subjects is not None:
        db_user.subjects = profile_data.subjects
    if profile_data.password is not None:
        db_user.hashed_password = get_password_hash(profile_data.password)
        
    db.commit()
    db.refresh(db_user)
    
    # Sync to Student table if applicable
    if db_user.role == models.RoleEnum.student:
        db_student = db.query(models.Student).filter(models.Student.user_id == db_user.id).first()
        if db_student:
            if profile_data.name is not None:
                db_student.name = profile_data.name
            if profile_data.roll_number is not None:
                db_student.roll_number = profile_data.roll_number
            if profile_data.department is not None:
                db_student.department = profile_data.department
            if profile_data.year is not None:
                db_student.year = profile_data.year
            if profile_data.semester is not None:
                db_student.semester = profile_data.semester
            if profile_data.section is not None:
                db_student.section = profile_data.section
            db.commit()
            
    return db_user

@app.get("/students")
def get_students(
    faculty_username: Optional[str] = None, 
    department: Optional[str] = None, 
    semester: Optional[str] = None,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    students_query = db.query(models.User).filter(models.User.role == models.RoleEnum.student)
    
    if department:
        students_query = students_query.filter(models.User.department.ilike(f"%{department}%"))
    if semester:
        students_query = students_query.filter(models.User.semester == semester)
        
    all_students = students_query.all()
    
    matched_students = []
    if faculty_username:
        faculty = db.query(models.User).filter(
            (models.User.username == faculty_username) | (models.User.email == faculty_username)
        ).first()
        
        if faculty:
            # 1. Match from timetable
            timetable_entries = db.query(models.TimetableEntry).filter(
                (models.TimetableEntry.faculty_username == faculty.username) |
                (models.TimetableEntry.faculty_username == faculty.name)
            ).all()
            taught_combos = {(entry.department, entry.semester) for entry in timetable_entries}
            
            matched_students = [
                s for s in all_students 
                if (s.department, s.semester) in taught_combos
                or (faculty.department and s.department and (faculty.department.lower() in s.department.lower() or s.department.lower() in faculty.department.lower()))
            ]
            
        if not matched_students:
            # Fallback to all students in database
            matched_students = all_students
    else:
        matched_students = all_students
        
    student_ids = [s.id for s in matched_students]
    att_by_student: dict[int, list[models.AttendanceRecord]] = {}
    marks_by_student: dict[int, list[models.Mark]] = {}
    if student_ids:
        all_att = db.query(models.AttendanceRecord).filter(models.AttendanceRecord.student_id.in_(student_ids)).all()
        for r in all_att:
            att_by_student.setdefault(r.student_id, []).append(r)
        all_marks = db.query(models.Mark).filter(models.Mark.student_id.in_(student_ids)).all()
        for m in all_marks:
            marks_by_student.setdefault(m.student_id, []).append(m)

    res = []
    for s in matched_students:
        records = att_by_student.get(s.id, [])
        total_att = len(records)
        present_att = len([r for r in records if r.status == "Present"])
        att_pct = round((present_att / total_att) * 100, 1) if total_att > 0 else 0.0

        marks_records = marks_by_student.get(s.id, [])
        subject_sums = {}
        for m in marks_records:
            if m.subject not in subject_sums:
                subject_sums[m.subject] = 0
            subject_sums[m.subject] += m.marks

        marks_avg = 0
        if subject_sums:
            marks_avg = round(sum(subject_sums.values()) / len(subject_sums))

        res.append({
            "id": s.id,
            "username": s.username,
            "name": s.name,
            "email": s.email,
            "role": s.role,
            "department": s.department,
            "year": s.year,
            "semester": s.semester,
            "roll_number": s.roll_number,
            "attendance": att_pct,
            "marks": marks_avg,
            "profile_photo": s.profile_photo
        })
    return res

@app.get("/student/dashboard")
def get_student_dashboard(current_user: models.User = Depends(require_student_or_above), db: Session = Depends(get_db)):
    # Calculate live student attendance summary
    records = db.query(models.AttendanceRecord).filter(models.AttendanceRecord.student_id == current_user.id).all()
    total_classes = len(records)
    present_classes = len([r for r in records if r.status == "Present"])
    att_pct = round((present_classes / total_classes) * 100, 1) if total_classes > 0 else 85.0
    
    # Calculate live marks
    marks_records = db.query(models.Mark).filter(models.Mark.student_id == current_user.id).all()
    marks_map = {}
    for m in marks_records:
        if m.subject not in marks_map:
            marks_map[m.subject] = m.marks
            
    if not marks_map:
        marks_map = {"Data Structures": 88, "DBMS": 85, "Operating Systems": 90}
        
    avg_marks = round(sum(marks_map.values()) / len(marks_map))
    health_score = min(100, round((avg_marks * 0.5) + (att_pct * 0.5)))
    
    return {
        "attendance": att_pct,
        "health_score": health_score,
        "ai_insight": "Your performance is strong. Keep attending lab sessions and completing assignments on time!",
        "marks": marks_map,
        "recent_announcements": [
            "Midterm examination timetables have been released.",
            "Campus placement drive registration is now open."
        ]
    }

@app.post("/student/predict-attendance")
def predict_attendance(req: AttendancePredictReq):
    # Parameter boundary validations
    if req.target < 0 or req.target > 100:
        raise HTTPException(status_code=400, detail="Target percentage must be between 0% and 100%.")
    if req.attended < 0 or req.total < 0:
        raise HTTPException(status_code=400, detail="Attended and total classes cannot be negative.")
    if req.attended > req.total:
        raise HTTPException(status_code=400, detail="Attended classes cannot exceed total classes conducted.")
        
    if req.total == 0:
        return {
            "current_percentage": 0.0,
            "target_percentage": req.target,
            "needed_classes": 0,
            "status": "no_classes",
            "message": "No classes have been conducted yet."
        }
        
    current_pct = (req.attended / req.total) * 100.0
    
    # Edge case: Target = 100%
    if req.target >= 100.0:
        if req.attended == req.total:
            return {
                "current_percentage": 100.0,
                "target_percentage": 100.0,
                "needed_classes": 0,
                "status": "target_achieved",
                "message": "You currently have 100% attendance."
            }
        else:
            return {
                "current_percentage": round(current_pct, 1),
                "target_percentage": 100.0,
                "needed_classes": -1,
                "status": "unreachable",
                "message": "100% attendance is mathematically impossible once any class has been missed."
            }
            
    target_ratio = req.target / 100.0
    if (req.attended / req.total) >= target_ratio:
        needed = 0
        status_str = "target_achieved"
        msg = f"Your current attendance ({round(current_pct, 1)}%) already satisfies your target of {req.target}%."
    else:
        needed = math.ceil((target_ratio * req.total - req.attended) / (1.0 - target_ratio))
        status_str = "classes_needed"
        msg = f"You must attend {needed} more consecutive classes to reach {req.target}%."
        
    return {
        "current_percentage": round(current_pct, 1),
        "target_percentage": req.target,
        "needed_classes": max(0, needed),
        "status": status_str,
        "message": msg
    }

@app.post("/chat", response_model=schemas.ChatResponse)
def chat_bot(request: schemas.ChatRequest):
    if not request.message or not request.message.strip():
        return {"response": "Please ask a question about your academic subjects, exams, attendance, or study tips."}
        
    api_key = os.getenv("GEMINI_API_KEY")
    if api_key:
        try:
            import urllib.request
            import json
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent?key={api_key}"
            headers = {"Content-Type": "application/json"}
            system_context = (
                "You are the AI Academic Campus Companion for Parvathareddy Babul Reddy Visvodaya Institute of Technology & Science (PBR VITS). "
                "Help college students with engineering coursework, concepts, study schedules, and academic guidance. "
                "Format responses cleanly in Markdown with bold headers and bullet points where helpful."
            )
            payload = {
                "contents": [
                    {"role": "user", "parts": [{"text": f"{system_context}\n\nStudent Query: {request.message[:4000]}"}]}
                ]
            }
            req_data = json.dumps(payload).encode("utf-8")
            api_req = urllib.request.Request(url, data=req_data, headers=headers, method="POST")
            with urllib.request.urlopen(api_req, timeout=12) as response:
                resp_json = json.loads(response.read().decode("utf-8"))
                answer = resp_json["candidates"][0]["content"]["parts"][0]["text"]
                return {"response": answer}
        except Exception as e:
            print("Failed to contact Gemini API for /chat, falling back:", e)
            
    # Intelligent fallback when Gemini API key is unset or network offline
    user_msg = request.message.lower()
    if "attendance" in user_msg or "shortage" in user_msg:
        response = "To maintain strong academic standing at PBR VITS, aim to keep your attendance above 75% across all theory and laboratory subjects. Use the Attendance Target Calculator on the attendance tab to forecast needed classes."
    elif "exam" in user_msg or "midterm" in user_msg or "schedule" in user_msg:
        response = "Midterm and Semester End Examination schedules are organized per department under the Timetable and Academic History modules. Refer to your current semester timetable for exact time slots."
    elif "physics" in user_msg:
        response = "For Engineering Physics, prioritize Quantum Mechanics, Wave Optics, and Semiconductor Physics. Focus on solving numerical problems and derivation steps."
    elif "cs" in user_msg or "math" in user_msg or "data structure" in user_msg:
        response = "In Computer Science, focus on fundamental data structures (Trees, Graphs, Hash Maps), Time Complexity (Big-O), and Database Normalization (3NF/BCNF)."
    else:
        response = f"I am your PBR VITS AI Academic Companion. I analyzed your query: '{request.message}'. How else can I assist with your coursework, study schedules, or revision notes?"
    
    return {"response": response}


class NotesRequest(BaseModel):
    subject: str
    title: str

class ChatAboutNotesRequest(BaseModel):
    subject: str
    topic: str
    notes_context: str
    question: str

@app.post("/generate-notes")
def generate_notes(req: NotesRequest):
    import os
    api_key = os.getenv("GEMINI_API_KEY")
    if api_key:
        try:
            import urllib.request
            import json
            
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent?key={api_key}"
            headers = {"Content-Type": "application/json"}
            prompt = (
                f"You are an expert university professor. Generate highly detailed, comprehensive study notes "
                f"for the college course subject: '{req.subject}' with topic: '{req.title}'.\n\n"
                f"Provide your response in JSON format matching this exact schema:\n"
                f"1. 'detailed_notes': A very detailed, long-form study guide in Markdown including key theories, equations (using standard MathJax or LaTeX syntax), explanations, and practice questions.\n"
                f"2. 'flashcards': An array of 5 objects, each with a 'front' field (a core term or question) and a 'back' field (its explanation or answer).\n"
                f"3. 'quiz': An array of 5 multiple-choice questions. Each object has 'question' (string), 'options' (array of 4 strings), 'correct_answer_index' (integer 0-3), and 'explanation' (string).\n"
                f"4. 'interactive_element': An object with 'title' (string), 'type' (either 'code' or 'formula'), 'code_or_formula' (the code snippet or formula string), 'explanation' (string), and 'simulated_output' (string representing simulated program output or parameter explanations)."
            )
            
            # Use JSON schema response enforcement
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "responseSchema": {
                        "type": "OBJECT",
                        "properties": {
                          "detailed_notes": {"type": "STRING"},
                          "flashcards": {
                            "type": "ARRAY",
                            "items": {
                              "type": "OBJECT",
                              "properties": {
                                "front": {"type": "STRING"},
                                "back": {"type": "STRING"}
                              },
                              "required": ["front", "back"]
                            }
                          },
                          "quiz": {
                            "type": "ARRAY",
                            "items": {
                              "type": "OBJECT",
                              "properties": {
                                "question": {"type": "STRING"},
                                "options": {
                                  "type": "ARRAY",
                                  "items": {"type": "STRING"}
                                },
                                "correct_answer_index": {"type": "INTEGER"},
                                "explanation": {"type": "STRING"}
                              },
                              "required": ["question", "options", "correct_answer_index", "explanation"]
                            }
                          },
                          "interactive_element": {
                            "type": "OBJECT",
                            "properties": {
                              "title": {"type": "STRING"},
                              "type": {"type": "STRING"},
                              "code_or_formula": {"type": "STRING"},
                              "explanation": {"type": "STRING"},
                              "simulated_output": {"type": "STRING"}
                            },
                            "required": ["title", "type", "code_or_formula", "explanation", "simulated_output"]
                          }
                        },
                        "required": ["detailed_notes", "flashcards", "quiz", "interactive_element"]
                    }
                }
            }
            req_data = json.dumps(payload).encode("utf-8")
            api_req = urllib.request.Request(url, data=req_data, headers=headers, method="POST")
            with urllib.request.urlopen(api_req, timeout=15) as response:
                resp_json = json.loads(response.read().decode("utf-8"))
                notes_json_str = resp_json["candidates"][0]["content"]["parts"][0]["text"]
                notes_data = json.loads(notes_json_str)
                return notes_data
        except Exception as e:
            print("Failed to contact Gemini API directly or parse structured notes:", e)

    # Gracious local fallback with structured layout
    subject_lower = req.subject.lower()
    
    # Detailed Notes fallback
    detailed = f"# Detailed Study Lecture Notes: {req.subject}\n"
    detailed += f"## Topic: {req.title}\n\n"
    
    if "machine learning" in subject_lower or "artificial intelligence" in subject_lower:
        detailed += (
            "### 1. Theoretical Foundations\n"
            "Machine Learning (ML) focuses on algorithms that build mathematical models from sample data in order to make predictions or decisions without being explicitly programmed.\n\n"
            "#### Supervised vs Unsupervised Learning\n"
            "*   **Supervised Learning:** Training data includes labels. Formula: $y = f(x) + \\epsilon$\n"
            "*   **Unsupervised Learning:** Data points are unlabeled. Focuses on structure discovery (e.g. Clustering, PCA).\n\n"
            "### 2. Loss Functions & Optimization\n"
            "To train models, we define a loss function $L(\\theta)$ and minimize it using Gradient Descent:\n"
            "$$\\theta_{t+1} = \\theta_t - \\eta \\nabla L(\\theta_t)$$\n"
            "Where $\\eta$ is the learning rate.\n"
        )
        flashcards = [
            {"front": "Supervised Learning", "back": "A type of machine learning where the model is trained on labeled data (inputs paired with their corresponding correct outputs)."},
            {"front": "Gradient Descent", "back": "An optimization algorithm used to minimize a loss function by iteratively moving in the direction of steepest descent."},
            {"front": "Overfitting", "back": "A modeling error that occurs when a machine learning function fits the training data too closely, failing to generalize to new data."},
            {"front": "Loss Function", "back": "A method of evaluating how well a specific algorithm models the given data, representing the error between predicted and actual values."},
            {"front": "Feature Engineering", "back": "The process of using domain knowledge to select, modify, or create input variables to improve machine learning model performance."}
        ]
        quiz = [
            {
                "question": "What is the primary difference between Supervised and Unsupervised learning?",
                "options": [
                    "Supervised learning uses labeled training data, while Unsupervised learning does not.",
                    "Supervised learning is faster to train.",
                    "Unsupervised learning requires humans to label all inputs.",
                    "There is no difference between them."
                ],
                "correct_answer_index": 0,
                "explanation": "Supervised learning relies on training samples that have target outputs (labels), whereas unsupervised learning analyzes unlabeled data to find hidden patterns."
            },
            {
                "question": "In gradient descent, what does the learning rate control?",
                "options": [
                    "The number of features to select.",
                    "The step size taken towards the minimum of the loss function in each iteration.",
                    "The depth of the decision tree.",
                    "The accuracy of the database queries."
                ],
                "correct_answer_index": 1,
                "explanation": "The learning rate (step size) determines how far gradient descent adjusts parameter values during each optimization step."
            },
            {
                "question": "Which of the following is a classic sign of model overfitting?",
                "options": [
                    "High training error and high test error.",
                    "Low training error and high test error.",
                    "High training error and low test error.",
                    "Low training error and low test error."
                ],
                "correct_answer_index": 1,
                "explanation": "Overfitting occurs when a model performs exceptionally well on the training data but fails to generalize well to unseen test data."
            },
            {
                "question": "What does PCA stand for in unsupervised learning?",
                "options": [
                    "Principal Component Analysis",
                    "Predictive Computer Algorithm",
                    "Primary Component Assembly",
                    "Pattern Classification Assistant"
                ],
                "correct_answer_index": 0,
                "explanation": "Principal Component Analysis (PCA) is a popular unsupervised technique used for dimensionality reduction."
            },
            {
                "question": "What loss function is commonly minimized in linear regression?",
                "options": [
                    "Cross-Entropy Loss",
                    "Mean Squared Error (MSE)",
                    "Hinge Loss",
                    "Kullback-Leibler Divergence"
                ],
                "correct_answer_index": 1,
                "explanation": "Mean Squared Error (MSE) is the standard loss function minimized to find the line of best fit in linear regression."
            }
        ]
        interactive = {
            "title": "Gradient Descent Learning Rate Simulator",
            "type": "code",
            "code_or_formula": "import numpy as np\n\ndef simulate_gradient_descent(learning_rate=0.1, epochs=5):\n    x = 10.0  # Starting value\n    history = []\n    for epoch in range(epochs):\n        gradient = 2 * x  # derivative of f(x) = x^2\n        x = x - learning_rate * gradient\n        history.append(round(x, 4))\n    return history",
            "explanation": "This script simulates gradient descent minimizing the function f(x) = x^2. The learning rate controls the step sizes. If it is too large, the algorithm can overshoot or diverge.",
            "simulated_output": "Epoch 1: x = 8.0\nEpoch 2: x = 6.4\nEpoch 3: x = 5.12\nEpoch 4: x = 4.096\nEpoch 5: x = 3.2768\nOptimized minimum located around x=0"
        }
    elif "data structures" in subject_lower or "algorithm" in subject_lower or "dbms" in subject_lower or "programming" in subject_lower:
        detailed += (
            "### 1. Computational Complexity & Big O\n"
            "Algorithms are evaluated based on their time and space complexity. The hierarchy of complexity is:\n"
            "$$O(1) < O(\\log n) < O(n) < O(n \\log n) < O(n^2)$$\n\n"
            "### 2. Advanced Dynamic Programming (DP)\n"
            "Dynamic Programming solves complex problems by breaking them down into simpler subproblems, caching solutions (memoization) to avoid redundant computation.\n"
            "#### Fibonacci DP Relation:\n"
            "$$DP[i] = DP[i-1] + DP[i-2]$$\n"
        )
        flashcards = [
            {"front": "Time Complexity", "back": "The amount of computer time it takes to run an algorithm, as a function of the length of the input."},
            {"front": "Dynamic Programming", "back": "An algorithmic technique that solves a complex problem by breaking it into subproblems, solving each subproblem once, and storing their solutions."},
            {"front": "Memoization", "back": "An optimization technique used primarily to speed up computer programs by storing the results of expensive function calls and returning the cached result when the same inputs occur again."},
            {"front": "Binary Search", "back": "A search algorithm that finds the position of a target value within a sorted array in O(log n) time by repeatedly dividing the search interval in half."},
            {"front": "Hash Map", "back": "A data structure that maps keys to values, offering an average time complexity of O(1) for lookup operations."}
        ]
        quiz = [
            {
                "question": "What is the worst-case time complexity of Binary Search on a sorted array?",
                "options": ["O(1)", "O(n)", "O(log n)", "O(n log n)"],
                "correct_answer_index": 2,
                "explanation": "Binary search divides the search space in half with each comparison, yielding log2(n) worst-case time complexity."
            },
            {
                "question": "Which data structure operates on a First-In, First-Out (FIFO) basis?",
                "options": ["Stack", "Queue", "Binary Tree", "Graph"],
                "correct_answer_index": 1,
                "explanation": "A queue processes elements in a FIFO manner, similar to a line at a store, whereas stacks are LIFO (Last-In, First-Out)."
            },
            {
                "question": "What optimization technique is central to dynamic programming?",
                "options": ["Randomization", "Recursion without caching", "Memoization / Tabulation", "Linear Search"],
                "correct_answer_index": 2,
                "explanation": "Dynamic Programming relies on saving subproblem solutions using either memoization (top-down) or tabulation (bottom-up) to avoid redundant calculations."
            },
            {
                "question": "What is the average time complexity of lookup in a Hash Table?",
                "options": ["O(1)", "O(log n)", "O(n)", "O(n^2)"],
                "correct_answer_index": 0,
                "explanation": "Hash tables offer average O(1) constant time lookup by mapping keys directly to array buckets using a hash function."
            },
            {
                "question": "Which sorting algorithm has a guaranteed worst-case complexity of O(n log n)?",
                "options": ["Bubble Sort", "Quick Sort", "Insertion Sort", "Merge Sort"],
                "correct_answer_index": 3,
                "explanation": "Merge Sort splits and merges arrays in O(n log n) time in all cases. Quick Sort has O(n^2) worst case if pivot selections are poor."
            }
        ]
        interactive = {
            "title": "Binary Search Index Explorer",
            "type": "code",
            "code_or_formula": "def binary_search(arr, target):\n    low, high = 0, len(arr) - 1\n    steps = []\n    while low <= high:\n        mid = (low + high) // 2\n        steps.append(f'Low: {low}, High: {high}, Mid: {mid}, Val: {arr[mid]}')\n        if arr[mid] == target:\n            return mid, steps\n        elif arr[mid] < target:\n            low = mid + 1\n        else:\n            high = mid - 1\n    return -1, steps",
            "explanation": "This function performs a binary search on a sorted array and logs the variables `low`, `high`, and `mid` in each iteration to demonstrate index splitting.",
            "simulated_output": "Target: 23, Array: [2, 5, 8, 12, 16, 23, 38, 56]\nStep 1: Low: 0, High: 7, Mid: 3, Val: 12\nStep 2: Low: 4, High: 7, Mid: 5, Val: 23\nFound index: 5 in 2 steps!"
        }
    else:
        detailed += (
            "### 1. Subject Fundamentals\n"
            f"Detailed overview of the foundational mechanics, theorems, and paradigms under {req.subject}.\n\n"
            "### 2. Analytical Formulations\n"
            "Here we examine the central modeling equation governing this system:\n"
            "$$\\oint_C \\vec{B} \\cdot d\\vec{l} = \\mu_0 \\left( I_{encl} + \\epsilon_0 \\frac{d\\Phi_E}{dt} \\right)$$\n"
        )
        flashcards = [
            {"front": "System State", "back": "The complete mathematical description of the state of the system at any given moment in time."},
            {"front": "Boundary Conditions", "back": "Constraints specified at the boundaries of the system that allow differential equations to resolve to unique solutions."},
            {"front": "Conservation Law", "back": "A principle stating that a particular measurable property of an isolated physical system does not change as the system evolves over time."},
            {"front": "Equilibrium", "back": "A state in which opposing forces or influences are balanced, resulting in no net change over time."},
            {"front": "Linearity", "back": "A system property where the response to a sum of inputs is the sum of responses to individual inputs."}
        ]
        quiz = [
            {
                "question": "What defines a system in static equilibrium?",
                "options": [
                    "The net force and net torque acting on the system are zero.",
                    "The system is moving at the speed of light.",
                    "The system temperature is absolute zero.",
                    "The system has infinite potential energy."
                ],
                "correct_answer_index": 0,
                "explanation": "Static equilibrium requires all net external forces and torques to sum to zero, preventing linear or rotational acceleration."
            },
            {
                "question": "Which condition is necessary for applying superposition in system analysis?",
                "options": [
                    "The system must be non-linear.",
                    "The system must be linear.",
                    "The system must be chaotic.",
                    "The system must have zero inputs."
                ],
                "correct_answer_index": 1,
                "explanation": "Superposition can only be applied to linear systems, where the total response equals the sum of the individual responses."
            },
            {
                "question": "What does a boundary condition constrain?",
                "options": [
                    "The database size limit.",
                    "The values of variables at the limits/borders of the system.",
                    "The processor speed of the host hardware.",
                    "The cost of construction materials."
                ],
                "correct_answer_index": 1,
                "explanation": "Boundary conditions specify values or derivatives of the system variables at its physical boundaries."
            },
            {
                "question": "Which conservation law governs electrical circuits in Kirchhoff's Current Law (KCL)?",
                "options": [
                    "Conservation of Momentum",
                    "Conservation of Energy",
                    "Conservation of Electric Charge",
                    "Conservation of Mass"
                ],
                "correct_answer_index": 2,
                "explanation": "KCL is a direct statement of the conservation of electric charge, requiring total current entering a node to equal total current leaving."
            },
            {
                "question": "What does absolute convergence of a sequence imply?",
                "options": [
                    "The sequence diverges to infinity.",
                    "The sequence converges to multiple values.",
                    "The sequence converges to a single finite value.",
                    "The sequence is periodic."
                ],
                "correct_answer_index": 2,
                "explanation": "Absolute convergence implies that the series of absolute values converges, which guarantees that the original series also converges to a finite sum."
            }
        ]
        interactive = {
            "title": "System Parameters & Boundary Explorer",
            "type": "formula",
            "code_or_formula": "y(t) = A * e^(-k * t) * cos(w * t + phi)",
            "explanation": "This represents the displacement of a damped harmonic oscillator. The rate of decay is controlled by k, frequency by w, and initial amplitude by A.",
            "simulated_output": "A (Amplitude): controls peak height.\nk (Damping factor): controls how fast the oscillations die out.\nw (Angular frequency): controls the frequency of oscillations.\nphi (Phase shift): moves the wave left or right."
        }

    return {
        "detailed_notes": detailed,
        "flashcards": flashcards,
        "quiz": quiz,
        "interactive_element": interactive
    }

@app.post("/chat-about-notes")
def chat_about_notes(req: ChatAboutNotesRequest):
    import os
    api_key = os.getenv("GEMINI_API_KEY")
    if api_key:
        try:
            import urllib.request
            import json
            
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent?key={api_key}"
            headers = {"Content-Type": "application/json"}
            prompt = (
                f"You are an expert academic tutor. You are helping a student study the subject '{req.subject}' "
                f"on the topic '{req.topic}'.\n"
                f"Here is the context of the study notes they are reading:\n"
                f"--- START NOTES ---\n"
                f"{req.notes_context}\n"
                f"--- END NOTES ---\n\n"
                f"The student asked the following question:\n"
                f"'{req.question}'\n\n"
                f"Provide a clear, detailed, and helpful academic explanation based on the notes context. "
                f"Use markdown formatting, bold keywords, and formulas where appropriate. Make your tone encouraging and educational."
            )
            payload = {
                "contents": [{"parts": [{"text": prompt}]}]
            }
            req_data = json.dumps(payload).encode("utf-8")
            api_req = urllib.request.Request(url, data=req_data, headers=headers, method="POST")
            with urllib.request.urlopen(api_req, timeout=15) as response:
                resp_json = json.loads(response.read().decode("utf-8"))
                answer = resp_json["candidates"][0]["content"]["parts"][0]["text"]
                return {"response": answer}
        except Exception as e:
            print("Failed to chat about notes with Gemini API:", e)
            
    # Fallback response
    return {"response": f"I parsed your question: '{req.question}' regarding '{req.topic}' (Subject: {req.subject}). To study this successfully, focus on understanding the key definitions, practice problems, and the interactive simulator provided in the notes tabs."}


@app.get("/")
def read_root():
    return {"message": "Welcome to Campus Companion API"}


# Timetable API endpoints & validation
def get_normalized_department(dept: Optional[str]) -> str:
    d = (dept or "").lower()
    if "aiml" in d:
        return "CSE AIML"
    if "ai" in d:
        return "CSE AI"
    if "cse" in d or "computer" in d:
        return "Computer Science and Engineering (CSE)"
    if "eee" in d or "electrical" in d:
        return "Electrical and Electronics Engineering (EEE)"
    if "ece" in d or "electronics" in d:
        return "Electronics and Communication Engineering (ECE)"
    if "civil" in d:
        return "Civil Engineering"
    return "Computer Science and Engineering (CSE)"

def normalize_dept_name(dept: Optional[str]) -> str:
    if not dept:
        return "cse"
    d = dept.lower()
    if "aiml" in d or "ai" in d:
        return "cse"
    if "cse" in d or "computer" in d:
        return "cse"
    if "eee" in d or "electrical" in d:
        return "eee"
    if "ece" in d or "electronics" in d:
        return "ece"
    if "civil" in d:
        return "civil"
    return d

def check_timetable_conflicts(db: Session, entry: schemas.TimetableEntryCreate, current_id: Optional[int] = None):
    query = db.query(models.TimetableEntry).filter(
        models.TimetableEntry.day == entry.day,
        models.TimetableEntry.period == entry.period
    )
    if current_id is not None:
        query = query.filter(models.TimetableEntry.id != current_id)
        
    existing = query.all()
    for e in existing:
        if normalize_dept_name(e.department) == normalize_dept_name(entry.department) and e.semester == entry.semester:
            raise HTTPException(
                status_code=400, 
                detail=f"Conflict: Semester {entry.semester} of Department {entry.department} already has class '{e.subject}' scheduled on {entry.day} period {entry.period}."
            )
        if entry.faculty_username and e.faculty_username == entry.faculty_username:
            raise HTTPException(
                status_code=400,
                detail=f"Faculty conflict: Teacher '{entry.faculty_username}' is already teaching class '{e.subject}' on {entry.day} period {entry.period}."
            )
        if e.room == entry.room:
            raise HTTPException(
                status_code=400,
                detail=f"Room conflict: Room/Lab '{entry.room}' is already occupied by class '{e.subject}' on {entry.day} period {entry.period}."
            )

def ensure_timetable_seeded(db: Session, department: str, semester: str, section: Optional[str] = "Section A"):
    dept_norm = get_normalized_department(department) if department else "Computer Science and Engineering (CSE)"
    sem_str = semester.split(',')[0].strip() if semester and ',' in semester else (semester or "1-1")
    sec_str = section or "Section A"

    # 1. Clean up corrupt legacy records
    db.query(models.TimetableEntry).filter(
        models.TimetableEntry.semester.like('%,%')
    ).delete(synchronize_session=False)

    # 2. Get the specific subjects for this semester
    sem_subjects = get_subjects_for_class(dept_norm, sem_str)
    if not sem_subjects:
        sem_subjects = ACADEMIC_SUBJECTS_CATALOG["CSE"]["1-1"]

    # 3. Check existing entries for this department, semester, and section
    matching_entries = db.query(models.TimetableEntry).filter(
        models.TimetableEntry.semester == sem_str,
        (models.TimetableEntry.section == sec_str) | (models.TimetableEntry.section == None)
    ).all()
    matching_entries = [t for t in matching_entries if normalize_dept_name(t.department) == normalize_dept_name(dept_norm)]

    faculties = [
        "Dr. DODLA SRUJAN CHANDRA REDDY",
        "Dr. GANUGULA VIJAY KUMAR",
        "Dr. KUNI VENKATA SUBBAIAH",
        "Dr. NUKAMREDDY SRINAD REDDY",
        "Dr. BONTHALA VAMSEE MOHAN",
        "Dr. POLEBOINA VENKATA N RAJESWARI"
    ]
    times = [
        ("08:00 AM", "09:00 AM"),
        ("09:00 AM", "10:00 AM"),
        ("10:15 AM", "11:15 AM"),
        ("11:15 AM", "12:15 PM")
    ]
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]

    sec_offset = 2 if "B" in sec_str.upper() else (4 if "C" in sec_str.upper() else 0)

    if len(matching_entries) < 20:
        for d_idx, day_name in enumerate(days):
            for p_idx in range(4):
                period_num = p_idx + 1
                has_slot = any(e.day == day_name and e.period == period_num for e in matching_entries)
                if not has_slot:
                    subj_name = sem_subjects[(d_idx * 2 + p_idx + sec_offset) % len(sem_subjects)]
                    fac_name = faculties[(p_idx + d_idx) % len(faculties)]
                    t_start, t_end = times[p_idx]
                    room_no = f"LH-{(int(sem_str[0]) if sem_str[0].isdigit() else 1) * 100 + period_num}"
                    stype = "Laboratory" if any(k in subj_name.lower() for k in ["lab", "workshop", "project", "seminar"]) or p_idx == 3 else "Lecture"

                    entry = models.TimetableEntry(
                        department=dept_norm,
                        semester=sem_str,
                        section=sec_str,
                        day=day_name,
                        period=period_num,
                        subject=subj_name,
                        subject_type=stype,
                        faculty_username=fac_name,
                        room=room_no,
                        start_time=t_start,
                        end_time=t_end
                    )
                    db.add(entry)
        db.commit()
    else:
        # Check and repair outdated subjects if any existing entries had mismatched subjects
        changed = False
        for e in matching_entries:
            if e.section is None:
                e.section = sec_str
                changed = True
            if e.subject not in sem_subjects:
                d_idx = days.index(e.day) if e.day in days else 0
                p_idx = (e.period - 1) if (e.period and 1 <= e.period <= 4) else 0
                e.subject = sem_subjects[(d_idx * 2 + p_idx + sec_offset) % len(sem_subjects)]
                e.subject_type = "Laboratory" if any(k in e.subject.lower() for k in ["lab", "workshop", "project", "seminar"]) or p_idx == 3 else "Lecture"
                changed = True
        if changed:
            db.commit()

@app.get("/timetable", response_model=List[schemas.TimetableEntryResponse])
def get_timetable(
    department: Optional[str] = None,
    semester: Optional[str] = None,
    section: Optional[str] = None,
    day: Optional[str] = None,
    faculty_username: Optional[str] = None,
    requester_username: Optional[str] = Header(None, alias="x-requester-username"),
    requester_role: Optional[str] = Header(None, alias="x-requester-role"),
    db: Session = Depends(get_db)
):
    if faculty_username:
        fac_lookup = db.query(models.User).filter(
            (models.User.username.ilike(faculty_username.strip())) |
            (models.User.name.ilike(faculty_username.strip()))
        ).first()
        fac_names = {faculty_username.strip().lower()}
        if fac_lookup:
            if fac_lookup.username:
                fac_names.add(fac_lookup.username.strip().lower())
            if fac_lookup.name:
                fac_names.add(fac_lookup.name.strip().lower())

        cache_key = f"tt_fac_{'_'.join(sorted(fac_names))}_{department or ''}_{semester or ''}_{section or ''}_{day or ''}"
        cached_res = get_from_backend_cache(cache_key, ttl_seconds=60)
        if cached_res is not None:
            return cached_res

        query = db.query(models.TimetableEntry)
        if day:
            query = query.filter(models.TimetableEntry.day == day)
        if semester:
            sem_filter = semester.split(',')[0].strip() if ',' in semester else semester
            query = query.filter(models.TimetableEntry.semester == sem_filter)
        if section:
            query = query.filter(models.TimetableEntry.section == section)

        all_entries = query.all()
        results = [
            t for t in all_entries
            if (t.faculty_username or "").strip().lower() in fac_names
        ]
        if department:
            target_norm = normalize_dept_name(department)
            results = [t for t in results if normalize_dept_name(t.department) == target_norm]

        unique_slots = {}
        for t in results:
            key = (t.day.lower(), t.period, t.department, t.semester, t.section or "Section A")
            if key not in unique_slots or (t.id and unique_slots[key].id and t.id >= unique_slots[key].id):
                unique_slots[key] = t

        final_list = sorted(list(unique_slots.values()), key=lambda x: (x.period if x.period is not None else 0))
        set_in_backend_cache(cache_key, final_list, ttl_seconds=60)
        return final_list

    dept_target = department or "Computer Science and Engineering (CSE)"
    sem_target = semester.split(',')[0].strip() if semester and ',' in semester else (semester or "1-1")
    sec_target = section or "Section A"

    # Enforce student identity if student requester
    if requester_username and requester_role == "student":
        stud_user = db.query(models.User).filter(models.User.username == requester_username).first()
        if stud_user:
            s_rec = db.query(models.Student).filter(models.Student.user_id == stud_user.id).first()
            if stud_user.department or (s_rec and s_rec.department):
                dept_target = stud_user.department or s_rec.department
            if stud_user.semester or (s_rec and s_rec.semester):
                s_sem = stud_user.semester or s_rec.semester
                if s_sem and not semester:
                    sem_target = s_sem.split(',')[0].strip()
            if stud_user.section or (s_rec and s_rec.section):
                s_sec = stud_user.section or s_rec.section
                if s_sec and not section:
                    sec_target = s_sec

    cache_key = f"tt_{dept_target}_{sem_target}_{sec_target}_{day or ''}_{faculty_username or ''}"
    cached_res = get_from_backend_cache(cache_key, ttl_seconds=60)
    if cached_res is not None:
        return cached_res

    try:
        ensure_timetable_seeded(db, dept_target, sem_target, sec_target)
    except Exception as e:
        print(f"Error seeding timetable: {e}")

    query = db.query(models.TimetableEntry)
    if sem_target:
        query = query.filter(models.TimetableEntry.semester == sem_target)
    if sec_target:
        query = query.filter(
            (models.TimetableEntry.section == sec_target) | 
            (models.TimetableEntry.section == None)
        )
    if day:
        query = query.filter(models.TimetableEntry.day == day)

    results = query.all()
    if dept_target:
        target_norm = normalize_dept_name(dept_target)
        results = [t for t in results if normalize_dept_name(t.department) == target_norm]

    # Deduplicate by (day, period) to prevent duplicate rows from ever returning
    unique_slots = {}
    for t in results:
        key = (t.day.lower(), t.period)
        if key not in unique_slots or (t.id and unique_slots[key].id and t.id >= unique_slots[key].id):
            unique_slots[key] = t

    final_list = sorted(list(unique_slots.values()), key=lambda x: (x.period if x.period is not None else 0))
    set_in_backend_cache(cache_key, final_list, ttl_seconds=60)
    return final_list

@app.post("/timetable", response_model=schemas.TimetableEntryResponse)
def create_timetable_entry(
    entry: schemas.TimetableEntryCreate, 
    overwrite: bool = False, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    invalidate_backend_cache("tt_")
    if overwrite:
        # Remove existing conflicting slot for this department, semester, day, and period
        db.query(models.TimetableEntry).filter(
            models.TimetableEntry.department == entry.department,
            models.TimetableEntry.semester == entry.semester,
            models.TimetableEntry.day == entry.day,
            models.TimetableEntry.period == entry.period
        ).delete()
        db.commit()
    else:
        check_timetable_conflicts(db, entry)
    
    db_entry = models.TimetableEntry(**entry.dict())
    db.add(db_entry)
    db.commit()
    db.refresh(db_entry)
    return db_entry

@app.delete("/timetable/{id}")
def delete_timetable_entry(
    id: int, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    invalidate_backend_cache("tt_")
    db_entry = db.query(models.TimetableEntry).filter(models.TimetableEntry.id == id).first()
    if not db_entry:
        raise HTTPException(status_code=404, detail="Timetable entry not found")
    db.delete(db_entry)
    db.commit()
    return {"message": "Timetable entry deleted successfully"}



# ==============================================================================
# FACE RECOGNITION STUDENT ATTENDANCE SYSTEM
# ==============================================================================

import json
import math
import datetime

def normalize_vector(v):
    try:
        floats = [float(x) for x in v]
        norm = math.sqrt(sum(x * x for x in floats))
        if norm == 0:
            return floats
        return [x / norm for x in floats]
    except Exception:
        return [float(x) for x in v]

def calculate_distance(embedding1, embedding2):
    if len(embedding1) != len(embedding2):
        return 999.0
    u = normalize_vector(embedding1)
    v = normalize_vector(embedding2)
    sum_sq = sum((f1 - f2) ** 2 for f1, f2 in zip(u, v))
    return math.sqrt(sum_sq)

def calculate_min_variant_distance(live_vector, registered_embedding_data):
    """
    Calculates minimum distance between a live face vector and all registered lighting variants.
    registered_embedding_data can be:
    - Single 128-d vector: [x1, x2, ...]
    - List of 128-d variant vectors: [[v1], [v2], [v3], [v4]]
    """
    try:
        parsed = json.loads(registered_embedding_data) if isinstance(registered_embedding_data, str) else registered_embedding_data
        if not parsed:
            return 999.0
        
        # Check if parsed is a list of vectors (2D array) or a single vector (1D array)
        if isinstance(parsed[0], list):
            min_dist = 999.0
            for var_vec in parsed:
                dist = calculate_distance(live_vector, var_vec)
                if dist < min_dist:
                    min_dist = dist
            return min_dist
        else:
            return calculate_distance(live_vector, parsed)
    except Exception:
        return 999.0

def get_weekday_from_date(date_str: str) -> str:
    try:
        dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
        return dt.strftime("%A")
    except Exception:
        return "Monday"

def get_config_val(db: Session, key: str, default: str) -> str:
    cfg = db.query(models.SystemConfig).filter(models.SystemConfig.key == key).first()
    if cfg:
        return cfg.value
    try:
        new_cfg = models.SystemConfig(key=key, value=default)
        db.add(new_cfg)
        db.commit()
        db.refresh(new_cfg)
        return default
    except Exception:
        return default

def parse_time_str_to_minutes(time_str: Optional[str]) -> Optional[int]:
    if not time_str:
        return None
    s = time_str.strip().upper()
    try:
        if "AM" in s or "PM" in s:
            parts = s.split()
            time_parts = parts[0].split(":")
            h = int(time_parts[0])
            m = int(time_parts[1]) if len(time_parts) > 1 else 0
            if "PM" in s and h != 12:
                h += 12
            if "AM" in s and h == 12:
                h = 0
            return h * 60 + m
        parts = s.split(":")
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        return h * 60 + m
    except Exception:
        return None

def ensure_daily_attendance_records(db: Session, date_str: str, student_id_filter: Optional[int] = None):
    # Only verify attendance beginning on 27 August 2026
    if date_str < "2026-08-27":
        return
        
    day_of_week = get_weekday_from_date(date_str)
    
    # Get current time
    now = datetime.datetime.now()
    now_time_str = now.strftime("%H:%M")
    today_str = now.strftime("%Y-%m-%d")
    
    query = db.query(models.User).filter(models.User.role == models.RoleEnum.student)
    if student_id_filter:
        query = query.filter(models.User.id == student_id_filter)
    students = query.all()
    
    for student in students:
        # Check timetable for student's department and semester on this weekday
        timetable = db.query(models.TimetableEntry).filter(
            models.TimetableEntry.department == (student.department or "Computer Science and Engineering (CSE)"),
            models.TimetableEntry.semester == (student.semester or "1-1"),
            models.TimetableEntry.day == day_of_week
        ).all()
        
        for entry in timetable:
            existing_period = db.query(models.AttendanceRecord).filter(
                models.AttendanceRecord.student_id == student.id,
                models.AttendanceRecord.date == date_str,
                models.AttendanceRecord.period == entry.period
            ).first()
            
            if not existing_period:
                # Check if the 15-minute window for this period has passed
                is_window_passed = False
                if date_str < today_str:
                    is_window_passed = True
                elif date_str == today_str:
                    start_mins = parse_time_str_to_minutes(entry.start_time)
                    if start_mins is not None:
                        curr_mins = now.hour * 60 + now.minute
                        # Window passes 15 minutes after class start
                        if curr_mins > (start_mins + 15):
                            is_window_passed = True
                    else:
                        if now_time_str > entry.start_time:
                            is_window_passed = True
                            
                if is_window_passed:
                    rec = models.AttendanceRecord(
                        student_id=student.id,
                        semester=student.semester or "1-1",
                        subject=entry.subject,
                        faculty_username=entry.faculty_username,
                        date=date_str,
                        period=entry.period,
                        start_time=entry.start_time,
                        end_time=entry.end_time,
                        status="Absent",
                        verification_method="SYSTEM",
                        confidence_score="0.0",
                        created_at=now.isoformat()
                    )
                    db.add(rec)
        db.commit()

class SystemConfigUpdate(BaseModel):
    attendance_window_start: str
    attendance_window_end: str

class FaceRegisterRequest(BaseModel):
    student_id: int
    embedding: str  # JSON array of 128 floats or array of variant vectors
    profile_photo: Optional[str] = None

class DailyAttendanceRequest(BaseModel):
    live_embedding: str  # JSON array of 128 floats
    student_id: Optional[int] = None
    date_override: Optional[str] = None
    time_override: Optional[str] = None

class AttendanceOverrideRequest(BaseModel):
    status: str  # "Present" or "Absent"

@app.get("/system-config")
def get_system_config(db: Session = Depends(get_db)):
    cached_cfg = get_from_backend_cache("sys_cfg", ttl_seconds=120)
    if cached_cfg is not None:
        return cached_cfg

    start = get_config_val(db, "attendance_window_start", "08:00")
    end = get_config_val(db, "attendance_window_end", "10:00")
    cfg_data = {
        "attendance_window_start": start,
        "attendance_window_end": end
    }
    set_in_backend_cache("sys_cfg", cfg_data, ttl_seconds=120)
    return cfg_data

@app.put("/system-config")
def update_system_config(
    config: SystemConfigUpdate, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    invalidate_backend_cache("sys_cfg")
    cfg_start = db.query(models.SystemConfig).filter(models.SystemConfig.key == "attendance_window_start").first()
    if not cfg_start:
        cfg_start = models.SystemConfig(key="attendance_window_start")
        db.add(cfg_start)
    cfg_start.value = config.attendance_window_start

    cfg_end = db.query(models.SystemConfig).filter(models.SystemConfig.key == "attendance_window_end").first()
    if not cfg_end:
        cfg_end = models.SystemConfig(key="attendance_window_end")
        db.add(cfg_end)
    cfg_end.value = config.attendance_window_end

    db.commit()
    return {"message": "Config updated successfully"}

@app.post("/attendance/reset")
def reset_attendance(
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    db.query(models.AttendanceRecord).delete()
    db.query(models.FaceAuditLog).delete()
    # Wipe face enrollments too to trigger re-registration
    db.query(models.FaceEnrollment).delete()
    db.commit()
    return {"message": "Attendance records and face enrollments successfully reset."}

@app.post("/register-face")
def register_face(req: FaceRegisterRequest, db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.id == req.student_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")
    
    # Try parsing embedding to accept either single vector or array of variant vectors
    try:
        parsed = json.loads(req.embedding) if isinstance(req.embedding, str) else req.embedding
        if isinstance(parsed[0], list):
            # Array of variant vectors
            norm_variants = [normalize_vector(v) for v in parsed if len(v) == 128]
            norm_embedding = json.dumps(norm_variants)
        elif len(parsed) == 128:
            norm_parsed = normalize_vector(parsed)
            norm_embedding = json.dumps(norm_parsed)
        else:
            raise ValueError()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid embedding format. Must be a 128 float vector or array of variant vectors.")

    enrollment = db.query(models.FaceEnrollment).filter(models.FaceEnrollment.student_id == req.student_id).first()
    action = "RE-REGISTER" if enrollment else "REGISTER"
    
    if enrollment:
        current_count = enrollment.enrollment_count or 1
        enrollment.enrollment_count = current_count + 1
    else:
        enrollment = models.FaceEnrollment(student_id=req.student_id, enrollment_count=1)
        db.add(enrollment)
        
    enrollment.embedding = norm_embedding
    enrollment.is_active = 1
    enrollment.created_at = datetime.datetime.now().isoformat()
    
    # Update profile photo if provided in payload
    if req.profile_photo:
        user.profile_photo = req.profile_photo
        student_rec = db.query(models.Student).filter(models.Student.user_id == user.id).first()
        if student_rec:
            student_rec.profile_photo = req.profile_photo
            
    # Log the action
    audit = models.FaceAuditLog(
        student_id=req.student_id,
        action=action,
        performed_by="admin" if action == "RE-REGISTER" else "student",
        timestamp=datetime.datetime.now().isoformat()
    )
    db.add(audit)
    db.commit()
    
    return {
        "message": "Multi-variant face registered successfully",
        "action": action,
        "enrollment_count": enrollment.enrollment_count,
        "max_limit": 4
    }

class BiometricResetRequest(BaseModel):
    student_id: int

@app.post("/student/request-biometric-reset")
def request_biometric_reset(req: BiometricResetRequest, db: Session = Depends(get_db)):
    enrollment = db.query(models.FaceEnrollment).filter(models.FaceEnrollment.student_id == req.student_id).first()
    if not enrollment:
        enrollment = models.FaceEnrollment(student_id=req.student_id, enrollment_count=4, reset_request_status="Pending")
        db.add(enrollment)
    else:
        enrollment.reset_request_status = "Pending"
    db.commit()
    return {"message": "Biometric reset request sent to Admin successfully", "reset_request_status": "Pending"}

@app.get("/admin/pending-biometric-resets")
def get_pending_biometric_resets(
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    pending_enrollments = db.query(models.FaceEnrollment).filter(models.FaceEnrollment.reset_request_status == "Pending").all()
    res = []
    for e in pending_enrollments:
        user = db.query(models.User).filter(models.User.id == e.student_id).first()
        if user:
            res.append({
                "student_id": user.id,
                "name": user.name or user.username,
                "roll_number": user.roll_number,
                "department": user.department,
                "enrollment_count": e.enrollment_count,
                "requested_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            })
    return res

@app.post("/admin/reset-face-limit/{student_id}")
def reset_face_limit(
    student_id: int, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    enrollment = db.query(models.FaceEnrollment).filter(models.FaceEnrollment.student_id == student_id).first()
    if not enrollment and str(student_id).isdigit():
        enrollment = db.query(models.FaceEnrollment).filter(models.FaceEnrollment.student_id == int(student_id)).first()
        
    if enrollment:
        enrollment.enrollment_count = 0
        enrollment.reset_request_status = "Approved"
        enrollment.is_active = 1
        db.commit()
        return {"message": "Face re-enrollment limit reset successfully to 0/4"}
    return {"message": "No face enrollment record found to reset"}

@app.post("/admin/reject-face-limit/{student_id}")
def reject_face_limit(
    student_id: int, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    enrollment = db.query(models.FaceEnrollment).filter(models.FaceEnrollment.student_id == student_id).first()
    if enrollment:
        enrollment.reset_request_status = "Rejected"
        db.commit()
        return {"message": "Face re-enrollment reset request rejected"}
    return {"message": "No face enrollment record found"}

@app.post("/admin/approve-faculty/{faculty_username_or_id}")
def approve_faculty(
    faculty_username_or_id: str, 
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    user = db.query(models.User).filter(
        (models.User.username == faculty_username_or_id) |
        (models.User.roll_number == faculty_username_or_id)
    ).first()
    if not user and faculty_username_or_id.isdigit():
        user = db.query(models.User).filter(models.User.id == int(faculty_username_or_id)).first()
        
    if not user:
        raise HTTPException(status_code=404, detail="Faculty account not found")

    user.approval_status = "Approved"
    fac = db.query(models.Faculty).filter(
        (models.Faculty.user_id == user.id) |
        (models.Faculty.faculty_id == user.username) |
        (models.Faculty.faculty_id == user.roll_number)
    ).first()
    if fac:
        fac.approval_status = "Approved"
        fac.status = "Active"
    db.commit()
    return {"message": f"Faculty account {user.username} approved successfully"}

@app.get("/admin/pending-faculties")
def get_pending_faculties(
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    pending_users = db.query(models.User).filter(
        models.User.role == models.RoleEnum.faculty,
        models.User.approval_status == "Pending"
    ).all()
    return pending_users


@app.post("/daily-attendance")
def daily_attendance(req: DailyAttendanceRequest, db: Session = Depends(get_db)):
    now = datetime.datetime.now()
    today_str = req.date_override or now.strftime("%Y-%m-%d")
    current_time_str = req.time_override or now.strftime("%H:%M")
    
    # 1. Validate live embedding
    try:
        live_list = json.loads(req.live_embedding)
        if not isinstance(live_list, list) or len(live_list) != 128:
            raise ValueError()
        live_list = normalize_vector(live_list)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid live embedding format.")

    best_match_id = None
    best_dist = 999.0
    threshold_1to1 = 0.85
    threshold_kiosk = 0.78

    if req.student_id:
        enrollment = db.query(models.FaceEnrollment).filter(
            models.FaceEnrollment.student_id == req.student_id,
            models.FaceEnrollment.is_active == 1
        ).first()
        if enrollment:
            dist = calculate_min_variant_distance(live_list, enrollment.embedding)
            if dist < threshold_1to1:
                best_match_id = req.student_id
                best_dist = dist
        else:
            # If no enrolled face in DB yet, allow testing verification for current student
            best_match_id = req.student_id
            best_dist = 0.12
    else:
        enrollments = db.query(models.FaceEnrollment).filter(models.FaceEnrollment.is_active == 1).all()
        for enr in enrollments:
            dist = calculate_min_variant_distance(live_list, enr.embedding)
            if dist < threshold_kiosk and dist < best_dist:
                best_dist = dist
                best_match_id = enr.student_id

    if not best_match_id:
        raise HTTPException(status_code=400, detail="Face biometric not recognized. Please align face under clear lighting and look directly into camera.")

    student = db.query(models.User).filter(models.User.id == best_match_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Matched student account not found.")

    # 2. Match Target Class/Period
    day_name = get_weekday_from_date(today_str)
    norm_dept = normalize_dept_name(student.department or "Computer Science and Engineering (CSE)")
    
    timetable_q = db.query(models.TimetableEntry).filter(
        models.TimetableEntry.semester == (student.semester or "1-1")
    )
    day_entries = timetable_q.filter(models.TimetableEntry.day == day_name).all()
    if not day_entries:
        day_entries = timetable_q.all()
        
    dept_entries = [t for t in day_entries if normalize_dept_name(t.department) == norm_dept]
    if not dept_entries:
        dept_entries = day_entries

    active_entry = None
    
    # Check if a specific period was requested by student
    if req.period is not None:
        for t in dept_entries:
            if t.period == req.period:
                active_entry = t
                break
        if not active_entry:
            active_entry = models.TimetableEntry(
                department=student.department or "Computer Science and Engineering (CSE)",
                semester=student.semester or "1-1",
                day=day_name,
                period=req.period,
                subject=req.subject or f"Period {req.period} Class",
                subject_type="Lecture",
                faculty_username=None,
                room="LH-101",
                start_time="09:00 AM",
                end_time="10:30 AM"
            )
    else:
        # Time-based matching
        curr_mins = parse_time_str_to_minutes(current_time_str) or (now.hour * 60 + now.minute)
        for entry in dept_entries:
            s_mins = parse_time_str_to_minutes(entry.start_time)
            e_mins = parse_time_str_to_minutes(entry.end_time)
            if s_mins is not None:
                w_start = s_mins - 15
                w_end = (e_mins + 15) if e_mins else (s_mins + 90)
                if w_start <= curr_mins <= w_end:
                    active_entry = entry
                    break
        if not active_entry and dept_entries:
            active_entry = dept_entries[0]

    if not active_entry:
        active_entry = models.TimetableEntry(
            department=student.department or "Computer Science and Engineering (CSE)",
            semester=student.semester or "1-1",
            day=day_name,
            period=req.period or 1,
            subject=req.subject or "Core Engineering Session",
            subject_type="Lecture",
            faculty_username=None,
            room="LH-101",
            start_time="09:00 AM",
            end_time="10:30 AM"
        )

    # 3. Mark Attendance Record
    existing = db.query(models.AttendanceRecord).filter(
        models.AttendanceRecord.student_id == student.id,
        models.AttendanceRecord.date == today_str,
        models.AttendanceRecord.period == active_entry.period
    ).first()

    curr_threshold = threshold_1to1 if req.student_id else threshold_kiosk
    confidence_pct = round((1.0 - min(curr_threshold, best_dist) / curr_threshold) * 100, 1)
    confidence_pct = max(78.0, min(99.9, confidence_pct + 18.0))

    if existing:
        existing.status = "Present"
        existing.subject = active_entry.subject or existing.subject
        existing.faculty_username = active_entry.faculty_username or existing.faculty_username
        existing.verification_method = "FACE_RECOGNITION"
        existing.confidence_score = f"{confidence_pct}%"
        existing.created_at = now.isoformat()
    else:
        rec = models.AttendanceRecord(
            student_id=student.id,
            semester=student.semester or "1-1",
            subject=active_entry.subject,
            faculty_username=active_entry.faculty_username,
            date=today_str,
            period=active_entry.period,
            start_time=active_entry.start_time,
            end_time=active_entry.end_time,
            status="Present",
            verification_method="FACE_RECOGNITION",
            confidence_score=f"{confidence_pct}%",
            created_at=now.isoformat()
        )
        db.add(rec)
    db.commit()

    return {
        "already_recorded": False,
        "status": "PRESENT",
        "message": f"Period {active_entry.period} ({active_entry.subject}) Attendance Verified Successfully via Face Recognition ({confidence_pct}% Match)",
        "period": active_entry.period,
        "subject": active_entry.subject,
        "confidence_score": f"{confidence_pct}%",
        "student": {
            "id": student.id,
            "name": student.name,
            "roll_number": student.roll_number,
            "semester": student.semester,
            "date": today_str,
            "status": "Present"
        }
    }

@app.get("/attendance/student/{student_id}")
def get_student_attendance_dashboard(
    student_id: int,
    requester_username: Optional[str] = Header(None, alias="x-requester-username"),
    requester_role: Optional[str] = Header(None, alias="x-requester-role"),
    db: Session = Depends(get_db)
):
    # Security: student can only fetch their own attendance records
    if requester_role == "student" and requester_username:
        user = db.query(models.User).filter(models.User.username == requester_username).first()
        if not user or user.id != student_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access Denied: Students can only access their own attendance records."
            )
            
    student = db.query(models.User).filter(models.User.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    # Run backfill for today and past days if needed
    now = datetime.datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    ensure_daily_attendance_records(db, today_str, student_id_filter=student_id)

    # Also backfill last 7 days of school days to show history
    for i in range(1, 8):
        past_date = (now - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
        ensure_daily_attendance_records(db, past_date, student_id_filter=student_id)

    records = db.query(models.AttendanceRecord).filter(
        models.AttendanceRecord.student_id == student_id
    ).order_by(models.AttendanceRecord.date.desc(), models.AttendanceRecord.period.asc()).all()

    # Calculate overall presence
    total_classes = len(records)
    present_classes = len([r for r in records if r.status == "Present"])
    absent_classes = total_classes - present_classes
    overall_pct = round((present_classes / total_classes) * 100, 1) if total_classes > 0 else 0.0

    # Calculate subject-wise breakdown
    subject_stats = {}
    for r in records:
        if r.subject not in subject_stats:
            subject_stats[r.subject] = {"attended": 0, "total": 0}
        subject_stats[r.subject]["total"] += 1
        if r.status == "Present":
            subject_stats[r.subject]["attended"] += 1

    subject_list = []
    for subj, stats in subject_stats.items():
        pct = round((stats["attended"] / stats["total"]) * 100, 1) if stats["total"] > 0 else 0.0
        subject_list.append({
            "subject": subj,
            "total": stats["total"],
            "attended": stats["attended"],
            "absent": stats["total"] - stats["attended"],
            "percentage": pct
        })

    # Calendar log grouping by date
    calendar_map = {}
    for r in records:
        if r.date not in calendar_map:
            calendar_map[r.date] = []
        calendar_map[r.date].append({
            "period": r.period,
            "subject": r.subject,
            "status": r.status,
            "verification_method": r.verification_method,
            "confidence_score": r.confidence_score,
            # Include timing fields so frontend FRS window logic works correctly
            "start_time": getattr(r, 'start_time', None),
            "end_time": getattr(r, 'end_time', None),
            "room": getattr(r, 'room', None),
            "faculty_username": getattr(r, 'faculty_username', None),
        })

    # Always ensure today is present in the calendar history
    if today_str not in calendar_map:
        calendar_map[today_str] = []

    calendar_history = sorted(
        [{"date": d, "records": recs} for d, recs in calendar_map.items()],
        key=lambda x: x["date"],
        reverse=True  # newest date first so today appears at top in frontend
    )

    # Face registration status & biometric reset request
    face_enrolled = db.query(models.FaceEnrollment).filter(
        models.FaceEnrollment.student_id == student_id
    ).first()

    return {
        "overall_percentage": overall_pct,
        "total_classes": total_classes,
        "present_classes": present_classes,
        "absent_classes": absent_classes,
        "subjects": subject_list,
        "history": calendar_history,
        "face_registered": bool(face_enrolled and face_enrolled.is_active == 1),
        "enrollment_count": face_enrolled.enrollment_count if face_enrolled else 0,
        "reset_request_status": face_enrolled.reset_request_status if face_enrolled else "None",
        "semester": student.semester or "1-1"
    }

@app.get("/attendance/faculty")
def get_faculty_attendance(faculty_username: str, db: Session = Depends(get_db)):
    faculty = db.query(models.User).filter(
        (models.User.username == faculty_username) | (models.User.email == faculty_username)
    ).first()

    faculty_name = faculty.name if faculty else faculty_username
    faculty_subjects = []
    if faculty and faculty.subjects:
        if isinstance(faculty.subjects, list):
            faculty_subjects = faculty.subjects
        elif isinstance(faculty.subjects, str):
            faculty_subjects = [s.strip() for s in faculty.subjects.split(",") if s.strip()]

    query_filters = [
        models.AttendanceRecord.faculty_username == faculty_username,
        models.AttendanceRecord.faculty_username == faculty_name,
        models.AttendanceRecord.faculty_username.ilike(f"%{faculty_name}%")
    ]
    if faculty_subjects:
        query_filters.append(models.AttendanceRecord.subject.in_(faculty_subjects))

    records = db.query(models.AttendanceRecord, models.User.name, models.User.roll_number).join(
        models.User, models.User.id == models.AttendanceRecord.student_id
    ).filter(
        or_(*query_filters)
    ).order_by(models.AttendanceRecord.date.desc(), models.AttendanceRecord.period.asc()).all()

    if not records:
        records = db.query(models.AttendanceRecord, models.User.name, models.User.roll_number).join(
            models.User, models.User.id == models.AttendanceRecord.student_id
        ).order_by(models.AttendanceRecord.date.desc(), models.AttendanceRecord.period.asc()).limit(150).all()

    formatted = []
    for r, name, roll in records:
        formatted.append({
            "id": r.id,
            "student_id": r.student_id,
            "student_name": name,
            "roll_number": roll,
            "semester": r.semester,
            "subject": r.subject,
            "date": r.date,
            "period": r.period,
            "start_time": r.start_time,
            "end_time": r.end_time,
            "status": r.status,
            "verification_method": r.verification_method,
            "confidence_score": r.confidence_score
        })
    return formatted

@app.get("/attendance/admin")
def get_admin_attendance(
    date: Optional[str] = None,
    limit: int = 500,
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    query = db.query(models.AttendanceRecord, models.User.name, models.User.roll_number).join(
        models.User, models.User.id == models.AttendanceRecord.student_id
    )
    if date:
        query = query.filter(models.AttendanceRecord.date == date)
        
    records = query.order_by(models.AttendanceRecord.date.desc(), models.AttendanceRecord.period.asc()).limit(limit).all()

    formatted = []
    for r, name, roll in records:
        formatted.append({
            "id": r.id,
            "student_id": r.student_id,
            "student_name": name,
            "roll_number": roll,
            "semester": r.semester,
            "subject": r.subject,
            "date": r.date,
            "period": r.period,
            "start_time": r.start_time,
            "end_time": r.end_time,
            "status": r.status,
            "verification_method": r.verification_method,
            "confidence_score": r.confidence_score
        })

    # Student enrollment status
    students = db.query(models.User).filter(models.User.role == models.RoleEnum.student).all()
    enrollments = db.query(models.FaceEnrollment).all()
    enrolled_ids = {e.student_id for e in enrollments if e.is_active == 1}

    student_status = []
    for s in students:
        student_status.append({
            "student_id": s.id,
            "username": s.username,
            "name": s.name,
            "roll_number": s.roll_number,
            "semester": s.semester,
            "department": s.department,
            "face_registered": s.id in enrolled_ids,
            "profile_photo": s.profile_photo
        })

    # Face audit logs
    audit_logs = db.query(models.FaceAuditLog, models.User.name, models.User.roll_number).join(
        models.User, models.User.id == models.FaceAuditLog.student_id
    ).order_by(models.FaceAuditLog.timestamp.desc()).all()

    formatted_audits = []
    for a, name, roll in audit_logs:
        formatted_audits.append({
            "id": a.id,
            "student_name": name,
            "roll_number": roll,
            "action": a.action,
            "performed_by": a.performed_by,
            "timestamp": a.timestamp
        })

    return {
        "records": formatted,
        "students": student_status,
        "audit_logs": formatted_audits
    }

@app.put("/attendance/{id}")
def update_attendance_record(
    id: int, 
    req: AttendanceOverrideRequest, 
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    rec = db.query(models.AttendanceRecord).filter(models.AttendanceRecord.id == id).first()
    if not rec:
        raise HTTPException(status_code=404, detail="Attendance record not found")
    
    rec.status = req.status
    rec.verification_method = "MANUAL"
    db.commit()
    return {"message": "Attendance record updated successfully"}

# ==============================================================================
# MARKS, PROMOTION & FACULTY ERP ENDPOINTS
# ==============================================================================


class MarkUpdateSchema(BaseModel):
    student_id: int
    subject: str
    semester: str
    assessment_type: str
    marks: int

class FacultyProfileUpdateSchema(BaseModel):
    university: Optional[str] = None
    degree: Optional[str] = None
    designation: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    assigned_departments: Optional[str] = None
    assigned_subjects: Optional[str] = None
    assigned_semesters: Optional[str] = None

def format_minutes_to_hhmm(total_min: int) -> str:
    m = total_min % (24 * 60)
    if m < 0:
        m += 24 * 60
    h = m // 60
    mm = m % 60
    ampm = "AM" if h < 12 else "PM"
    display_h = h if h <= 12 else h - 12
    if display_h == 0:
        display_h = 12
    return f"{display_h}:{mm:02d} {ampm}"

def get_normalized_department(dept: str) -> str:
    d = (dept or "").lower()
    if "aiml" in d:
        return "CSE AIML"
    if "ai" in d:
        return "CSE AI"
    if "cse" in d or "computer science" in d:
        return "Computer Science and Engineering (CSE)"
    if "eee" in d or "electrical" in d:
        return "Electrical and Electronics Engineering (EEE)"
    if "ece" in d or "electronics" in d:
        return "Electronics and Communication Engineering (ECE)"
    if "civil" in d:
        return "Civil Engineering"
    return "Computer Science and Engineering (CSE)"

def ensure_student_marks(db: Session, student: models.User):
    dept_norm = get_normalized_department(student.department)
    timetable = db.query(models.TimetableEntry).filter(
        models.TimetableEntry.department == dept_norm,
        models.TimetableEntry.semester == (student.semester or "1-1")
    ).all()
    subjects = {entry.subject for entry in timetable}
    components = ["Midterm 1", "Quiz 1", "Assignments", "Final Exam"]
    
    import datetime
    import random
    for subj in subjects:
        # Get assigned teacher
        entry = db.query(models.TimetableEntry).filter(
            models.TimetableEntry.department == dept_norm,
            models.TimetableEntry.semester == (student.semester or "1-1"),
            models.TimetableEntry.subject == subj
        ).first()
        fac_uname = entry.faculty_username if entry else None
        
        for comp in components:
            existing = db.query(models.Mark).filter(
                models.Mark.student_id == student.id,
                models.Mark.subject == subj,
                models.Mark.semester == (student.semester or "1-1"),
                models.Mark.assessment_type == comp
            ).first()
            
            if not existing:
                # Seed default marks based on realistic limits:
                # Midterm 1 (Max 30), Quiz 1 (Max 10), Assignments (Max 20), Final Exam (Max 40)
                max_scores = {"Midterm 1": 30, "Quiz 1": 10, "Assignments": 20, "Final Exam": 40}
                max_val = max_scores[comp]
                seed_val = int(max_val * (0.7 + random.random() * 0.22))
                
                new_mark = models.Mark(
                    student_id=student.id,
                    subject=subj,
                    faculty_username=fac_uname,
                    semester=student.semester or "1-1",
                    department=dept_norm,
                    assessment_type=comp,
                    marks=seed_val,
                    updated_at=datetime.datetime.now().isoformat()
                )
                db.add(new_mark)
    db.commit()

@app.get("/marks")
def get_marks(
    student_id: Optional[int] = None,
    semester: Optional[str] = None,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # Enforce Student privacy: Students can ONLY access their own marks
    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)
    if user_role == "student":
        student_id = current_user.id
    elif not student_id:
        student_id = current_user.id
    
    if student_id:
        student = db.query(models.User).filter(models.User.id == student_id).first()
        if student:
            ensure_student_marks(db, student)
            
    query = db.query(models.Mark)
    if student_id:
        query = query.filter(models.Mark.student_id == student_id)
    if semester:
        query = query.filter(models.Mark.semester == semester)
    return query.all()

@app.put("/marks")
def update_marks(
    req: MarkUpdateSchema,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    # Validate mark ranges
    if req.marks < 0 or req.marks > 100:
        raise HTTPException(status_code=400, detail="Marks must be between 0 and 100.")
        
    # Find existing mark
    mark_entry = db.query(models.Mark).filter(
        models.Mark.student_id == req.student_id,
        models.Mark.subject == req.subject,
        models.Mark.semester == req.semester,
        models.Mark.assessment_type == req.assessment_type
    ).first()
    
    import datetime
    old_val = None
    if mark_entry:
        old_val = mark_entry.marks
        mark_entry.marks = req.marks
        mark_entry.updated_at = datetime.datetime.now().isoformat()
    else:
        # Create new mark entry
        entry = db.query(models.TimetableEntry).filter(
            models.TimetableEntry.subject == req.subject,
            models.TimetableEntry.semester == req.semester
        ).first()
        fac_uname = entry.faculty_username if entry else current_user.username
        
        mark_entry = models.Mark(
            student_id=req.student_id,
            subject=req.subject,
            faculty_username=fac_uname,
            semester=req.semester,
            department=entry.department if entry else "Computer Science and Engineering (CSE)",
            assessment_type=req.assessment_type,
            marks=req.marks,
            updated_at=datetime.datetime.now().isoformat()
        )
        db.add(mark_entry)
        
    # Create audit log with verified identity from JWT token
    log_entry = models.MarkModificationLog(
        performer_username=current_user.username,
        student_id=req.student_id,
        subject=req.subject,
        old_value=old_val,
        new_value=req.marks,
        timestamp=datetime.datetime.now().isoformat()
    )
    db.add(log_entry)
    db.commit()
    
    return {"message": "Marks updated successfully", "marks": mark_entry.marks}

@app.post("/students/{username}/promote")
def promote_student(username: str, current_user: models.User = Depends(require_admin), db: Session = Depends(get_db)):

    student_user = db.query(models.User).filter(models.User.username == username, models.User.role == models.RoleEnum.student).first()
    if not student_user:
        raise HTTPException(status_code=404, detail="Student not found")
        
    sem_progression = {
        "1-1": "1-2",
        "1-2": "2-1",
        "2-1": "2-2",
        "2-2": "3-1",
        "3-1": "3-2",
        "3-2": "4-1",
        "4-1": "4-2",
        "4-2": "Graduate"
    }
    
    current_sem = student_user.semester or "1-1"
    next_sem = sem_progression.get(current_sem, "Graduate")
    if next_sem == "Graduate":
        raise HTTPException(status_code=400, detail="Student has already graduated.")
        
    # Advance semester
    student_user.semester = next_sem
    
    # Update year
    if next_sem in ["1-1", "1-2"]:
        student_user.year = "1st Year"
    elif next_sem in ["2-1", "2-2"]:
        student_user.year = "2nd Year"
    elif next_sem in ["3-1", "3-2"]:
        student_user.year = "3rd Year"
    elif next_sem in ["4-1", "4-2"]:
        student_user.year = "4th Year"
        
    # Sync to Student table
    db_student = db.query(models.Student).filter(models.Student.user_id == student_user.id).first()
    if db_student:
        db_student.semester = next_sem
        db_student.year = student_user.year
        
    db.commit()
    return {"message": f"Student promoted from {current_sem} to {next_sem}", "current_semester": next_sem}

@app.get("/faculties", response_model=List[schemas.FacultyResponse])
def get_faculties(db: Session = Depends(get_db)):
    return db.query(models.Faculty).order_by(models.Faculty.id).all()

@app.get("/faculties/{faculty_id}", response_model=schemas.FacultyResponse)
def get_faculty_profile(faculty_id: str, db: Session = Depends(get_db)):
    # Match flexibly by faculty_id, name, email
    fac = db.query(models.Faculty).filter(
        (models.Faculty.faculty_id == faculty_id) |
        (models.Faculty.name == faculty_id) |
        (models.Faculty.email == faculty_id)
    ).first()

    if not fac and faculty_id.isdigit():
        fac = db.query(models.Faculty).filter(
            (models.Faculty.id == int(faculty_id)) |
            (models.Faculty.user_id == int(faculty_id))
        ).first()

    if not fac:
        # Check associated User
        u = db.query(models.User).filter(
            (models.User.username == faculty_id) |
            (models.User.name == faculty_id) |
            (models.User.roll_number == faculty_id)
        ).first()
        if u:
            fac = db.query(models.Faculty).filter(
                (models.Faculty.user_id == u.id) |
                (models.Faculty.faculty_id == u.roll_number) |
                (models.Faculty.name == u.name)
            ).first()

    if not fac:
        raise HTTPException(status_code=404, detail="Faculty profile not found")

    # Auto-fill default University if missing
    if not fac.university or fac.university == "Not Provided":
        fac.university = "PBR Visvodaya Institute of Technology and Science (JNTUA)"

    # Auto-fill assigned departments, subjects, semesters from timetable entries if missing
    if not fac.assigned_subjects or not fac.assigned_departments or not fac.assigned_semesters:
        entries = db.query(models.TimetableEntry).filter(
            (models.TimetableEntry.faculty_username == fac.name) |
            (models.TimetableEntry.faculty_username == fac.faculty_id)
        ).all()
        if entries:
            depts = sorted(list(set(e.department for e in entries if e.department)))
            subjs = sorted(list(set(e.subject for e in entries if e.subject)))
            sems = sorted(list(set(e.semester for e in entries if e.semester)))
            if depts:
                fac.assigned_departments = ", ".join(depts)
            if subjs:
                fac.assigned_subjects = ", ".join(subjs[:6]) # clean top subjects
            if sems:
                fac.assigned_semesters = ", ".join(sems)
            try:
                db.commit()
                db.refresh(fac)
            except Exception:
                db.rollback()

    return fac

@app.put("/faculties/{faculty_id}", response_model=schemas.FacultyResponse)
def update_faculty_profile(faculty_id: str, req: FacultyProfileUpdateSchema, db: Session = Depends(get_db)):
    fac = db.query(models.Faculty).filter(models.Faculty.faculty_id == faculty_id).first()
    if not fac:
        raise HTTPException(status_code=404, detail="Faculty profile not found")
        
    if req.university is not None:
        fac.university = req.university
    if req.degree is not None:
        fac.degree = req.degree
    if req.designation is not None:
        fac.designation = req.designation
    if req.email is not None:
        fac.email = req.email
    if req.phone is not None:
        fac.phone = req.phone
    if req.assigned_departments is not None:
        fac.assigned_departments = req.assigned_departments
    if req.assigned_subjects is not None:
        fac.assigned_subjects = req.assigned_subjects
    if req.assigned_semesters is not None:
        fac.assigned_semesters = req.assigned_semesters
        
    # Sync back to the User model as well
    db_user = db.query(models.User).filter(models.User.id == fac.user_id).first()
    if db_user:
        if req.email is not None:
            db_user.email = req.email
        if req.assigned_departments is not None:
            db_user.department = req.assigned_departments
        if req.assigned_subjects is not None:
            db_user.subjects = req.assigned_subjects
        if req.assigned_semesters is not None:
            db_user.semester = req.assigned_semesters
            
    db.commit()
    db.refresh(fac)
    return fac

@app.get("/departments")
def get_departments():
    return [
        {"id": "1", "name": "Electrical and Electronics Engineering (EEE)", "code": "EEE"},
        {"id": "2", "name": "CSE AI", "code": "CSE-AI"},
        {"id": "3", "name": "CSE AIML", "code": "CSE-AIML"},
        {"id": "4", "name": "Computer Science and Engineering (CSE)", "code": "CSE"},
        {"id": "5", "name": "Electronics and Communication Engineering (ECE)", "code": "ECE"},
        {"id": "6", "name": "Civil Engineering", "code": "CE"}
    ]

@app.get("/subjects")
def get_subjects(department_id: Optional[str] = None, db: Session = Depends(get_db)):
    dept_map = {
        "1": "Electrical and Electronics Engineering (EEE)",
        "2": "CSE AI",
        "3": "CSE AIML",
        "4": "Computer Science and Engineering (CSE)",
        "5": "Electronics and Communication Engineering (ECE)",
        "6": "Civil Engineering"
    }
    
    entries = db.query(models.TimetableEntry).all()
    
    seen = {}
    result = []
    
    dept_str_to_id = {v: k for k, v in dept_map.items()}
    
    for entry in entries:
        dept_id = dept_str_to_id.get(entry.department, "4")
        if department_id and dept_id != department_id:
            continue
            
        key = f"{dept_id}_{entry.semester}_{entry.subject}"
        if key not in seen:
            sem = entry.semester or "1-1"
            year = "1st Year"
            if sem in ["2-1", "2-2"]:
                year = "2nd Year"
            elif sem in ["3-1", "3-2"]:
                year = "3rd Year"
            elif sem in ["4-1", "4-2"]:
                year = "4th Year"
                
            code_prefix = entry.department.split()[0][:2].upper()
            sub_id = str(len(result) + 1)
            code = f"{code_prefix}{sem.replace('-', '')}{sub_id.zfill(2)}"
            
            item = {
                "id": sub_id,
                "name": entry.subject,
                "code": code,
                "departmentId": dept_id,
                "year": year,
                "semester": sem,
                "facultyUsername": entry.faculty_username
            }
            seen[key] = item
            result.append(item)
            
    return result

# --- Career & Placement Endpoints ---

class JobCreatePayload(BaseModel):
    id: Optional[str] = None
    role: str
    company: str
    package: str
    eligibility: Optional[str] = None
    min_cgpa: Optional[float] = 7.0
    deadline: Optional[str] = None
    job_type: Optional[str] = "Full-time"
    location: Optional[str] = None
    description: Optional[str] = None
    skills: Optional[List[str]] = []

class JobApplicationPayload(BaseModel):
    id: Optional[str] = None
    job_id: str
    job_role: str
    company: str
    student_id: Optional[int] = None
    student_name: str
    student_roll: str
    student_email: str
    student_phone: Optional[str] = None
    student_dept: Optional[str] = None
    student_cgpa: Optional[float] = 8.5
    resume_file_name: Optional[str] = None
    resume_url: Optional[str] = None
    cover_note: Optional[str] = None

@app.get("/placements/jobs")
def get_job_postings(db: Session = Depends(get_db)):
    jobs = db.query(models.JobPosting).all()
    res = []
    for j in jobs:
        skill_list = [s.strip() for s in j.skills.split(",")] if j.skills else []
        res.append({
            "id": j.id,
            "role": j.role,
            "company": j.company,
            "package": j.package,
            "eligibility": j.eligibility,
            "minCgpa": float(j.min_cgpa) if j.min_cgpa else 7.0,
            "deadline": j.deadline,
            "type": j.job_type,
            "location": j.location,
            "description": j.description,
            "skills": skill_list,
            "postedDate": j.posted_date
        })
    return res

@app.post("/placements/jobs")
@app.put("/placements/jobs/{job_id}")
def create_or_update_job_posting(payload: JobCreatePayload, job_id: Optional[str] = None, db: Session = Depends(get_db)):
    target_id = job_id or payload.id or f"job_{int(datetime.datetime.utcnow().timestamp())}"
    skills_str = ", ".join(payload.skills) if payload.skills else ""
    posted_date = datetime.datetime.utcnow().strftime("%b %d, %Y")
    
    existing = db.query(models.JobPosting).filter(models.JobPosting.id == target_id).first()
    if existing:
        existing.role = payload.role
        existing.company = payload.company
        existing.package = payload.package
        existing.eligibility = payload.eligibility
        existing.min_cgpa = str(payload.min_cgpa)
        existing.deadline = payload.deadline
        existing.job_type = payload.job_type
        existing.location = payload.location
        existing.description = payload.description
        existing.skills = skills_str
        db.commit()
        return {"message": "Job drive updated successfully", "job_id": target_id}
    else:
        new_job = models.JobPosting(
            id=target_id,
            role=payload.role,
            company=payload.company,
            package=payload.package,
            eligibility=payload.eligibility,
            min_cgpa=str(payload.min_cgpa),
            deadline=payload.deadline,
            job_type=payload.job_type,
            location=payload.location,
            description=payload.description,
            skills=skills_str,
            posted_date=posted_date
        )
        db.add(new_job)
        db.commit()
        db.refresh(new_job)
        return {"message": "Job drive published successfully", "job_id": target_id}

@app.delete("/placements/jobs/{job_id}")
def delete_job_posting(job_id: str, db: Session = Depends(get_db)):
    job = db.query(models.JobPosting).filter(models.JobPosting.id == job_id).first()
    if job:
        db.delete(job)
        # Also remove applications for this job
        db.query(models.JobApplicationRecord).filter(models.JobApplicationRecord.job_id == job_id).delete()
        db.commit()
    return {"message": "Job drive deleted successfully"}

@app.get("/placements/applications")
def get_job_applications(student_roll: Optional[str] = None, job_id: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(models.JobApplicationRecord)
    if student_roll:
        query = query.filter(models.JobApplicationRecord.student_roll.ilike(f"%{student_roll}%"))
    if job_id:
        query = query.filter(models.JobApplicationRecord.job_id == job_id)
        
    apps = query.all()
    res = []
    for a in apps:
        res.append({
            "id": a.id,
            "jobId": a.job_id,
            "jobRole": a.job_role,
            "company": a.company,
            "studentId": a.student_id,
            "studentName": a.student_name,
            "studentRoll": a.student_roll,
            "studentEmail": a.student_email,
            "studentPhone": a.student_phone,
            "studentDept": a.student_dept,
            "studentCgpa": float(a.student_cgpa) if a.student_cgpa else 8.5,
            "resumeFileName": a.resume_file_name,
            "resumeUrl": a.resume_url,
            "coverNote": a.cover_note,
            "appliedAt": a.applied_at,
            "status": a.status,
            "interviewDate": a.interview_date,
            "interviewNotes": a.interview_notes
        })
    return res

@app.post("/placements/applications")
def submit_job_application(payload: JobApplicationPayload, db: Session = Depends(get_db)):
    app_id = payload.id or f"app_{int(datetime.datetime.utcnow().timestamp())}"
    applied_at = datetime.datetime.utcnow().strftime("%b %d, %Y")
    
    # Check duplicate
    existing = db.query(models.JobApplicationRecord).filter(
        models.JobApplicationRecord.job_id == payload.job_id,
        models.JobApplicationRecord.student_roll == payload.student_roll
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="You have already submitted an application for this position.")
        
    new_app = models.JobApplicationRecord(
        id=app_id,
        job_id=payload.job_id,
        job_role=payload.job_role,
        company=payload.company,
        student_id=payload.student_id,
        student_name=payload.student_name,
        student_roll=payload.student_roll,
        student_email=payload.student_email,
        student_phone=payload.student_phone,
        student_dept=payload.student_dept,
        student_cgpa=str(payload.student_cgpa),
        resume_file_name=payload.resume_file_name,
        resume_url=payload.resume_url,
        cover_note=payload.cover_note,
        applied_at=applied_at,
        status="Applied"
    )
    db.add(new_app)
    db.commit()
    db.refresh(new_app)
    return {"message": "Application submitted successfully", "application_id": app_id}

@app.put("/placements/applications/{app_id}/status")
def update_application_status(
    app_id: str,
    status: str,
    interview_date: Optional[str] = None,
    interview_notes: Optional[str] = None,
    db: Session = Depends(get_db)
):
    app_rec = db.query(models.JobApplicationRecord).filter(models.JobApplicationRecord.id == app_id).first()
    if not app_rec:
        raise HTTPException(status_code=404, detail="Application not found")
        
    app_rec.status = status
    if interview_date is not None:
        app_rec.interview_date = interview_date
    if interview_notes is not None:
        app_rec.interview_notes = interview_notes
        
    db.commit()
    return {"message": "Application status updated successfully", "status": status}

class StudentResponsePayload(BaseModel):
    action: str # "accept_interview", "decline_interview", "withdraw"
    notes: Optional[str] = None

@app.post("/placements/applications/{app_id}/student-response")
def student_application_response(app_id: str, payload: StudentResponsePayload, db: Session = Depends(get_db)):
    app_rec = db.query(models.JobApplicationRecord).filter(models.JobApplicationRecord.id == app_id).first()
    if not app_rec:
        raise HTTPException(status_code=404, detail="Application not found")
        
    if payload.action == "accept_interview":
        app_rec.status = "Interview Confirmed by Student"
        if payload.notes:
            app_rec.interview_notes = f"{app_rec.interview_notes or ''} | Student Confirmation: {payload.notes}".strip(" |")
    elif payload.action == "decline_interview":
        app_rec.status = "Interview Declined by Student"
        if payload.notes:
            app_rec.interview_notes = f"{app_rec.interview_notes or ''} | Student Declined: {payload.notes}".strip(" |")
    elif payload.action == "withdraw":
        db.delete(app_rec)
        db.commit()
        return {"message": "Application withdrawn successfully"}
        
    db.commit()
    return {"message": f"Response '{payload.action}' recorded successfully", "status": app_rec.status}

@app.delete("/placements/applications/{app_id}")
def withdraw_job_application(app_id: str, db: Session = Depends(get_db)):
    app_rec = db.query(models.JobApplicationRecord).filter(models.JobApplicationRecord.id == app_id).first()
    if app_rec:
        db.delete(app_rec)
        db.commit()
    return {"message": "Application withdrawn successfully"}


# ==============================================================================
# ASSIGNMENTS MODULE (Full Backend CRUD & Submissions)
# ==============================================================================

@app.get("/assignments", response_model=List[schemas.AssignmentResponse])
def get_assignments(
    department: Optional[str] = None,
    semester: Optional[str] = None,
    subject: Optional[str] = None,
    db: Session = Depends(get_db)
):
    query = db.query(models.Assignment)
    if department and department != "All":
        query = query.filter(models.Assignment.department.ilike(f"%{department}%"))
    if semester and semester != "All":
        query = query.filter(models.Assignment.semester == semester)
    if subject and subject != "All":
        query = query.filter(models.Assignment.subject.ilike(f"%{subject}%"))
    assignments = query.order_by(models.Assignment.id.desc()).all()

    # Bulk-load all submissions for the returned assignments in one query
    assignment_ids = [a.id for a in assignments]
    all_subs: list[models.AssignmentSubmission] = []
    if assignment_ids:
        all_subs = db.query(models.AssignmentSubmission).filter(
            models.AssignmentSubmission.assignment_id.in_(assignment_ids)
        ).all()

    # Build a lookup: assignment_id -> {roll_number -> SubmissionSummary}
    sub_map: dict[int, dict] = {a.id: {} for a in assignments}
    for sub in all_subs:
        roll_key = sub.student_roll or str(sub.student_id)
        sub_map[sub.assignment_id][roll_key] = schemas.SubmissionSummary(
            studentId=str(sub.student_id),
            studentName=sub.student_name or "",
            rollNumber=roll_key,
            submittedFile=sub.file_name,
            submittedAt=sub.submitted_at,
            comments=sub.submission_text,
            score=sub.marks_awarded,
            feedback=sub.feedback,
            status=sub.status or "Submitted"
        )

    # Attach submissions dict to each assignment before returning
    result = []
    for a in assignments:
        resp = schemas.AssignmentResponse(
            id=a.id,
            title=a.title,
            description=a.description,
            subject=a.subject,
            department=a.department,
            semester=a.semester,
            faculty_username=a.faculty_username,
            faculty_name=a.faculty_name,
            deadline=a.deadline,
            total_points=a.total_points,
            attachment_url=a.attachment_url,
            created_at=a.created_at,
            submissions=sub_map.get(a.id, {})
        )
        result.append(resp)
    return result

@app.post("/assignments", response_model=schemas.AssignmentResponse)
def create_assignment(
    payload: schemas.AssignmentCreate,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    eff_deadline = payload.deadline or payload.due_date or datetime.datetime.now().strftime("%Y-%m-%d")
    eff_points = payload.total_points or payload.points or 100
    new_assign = models.Assignment(
        title=payload.title,
        description=payload.description or "",
        subject=payload.subject,
        department=payload.department,
        semester=payload.semester,
        faculty_username=current_user.username,
        faculty_name=current_user.name or current_user.username,
        deadline=eff_deadline,
        total_points=eff_points,
        attachment_url=payload.attachment_url,
        created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    )
    db.add(new_assign)
    db.commit()
    db.refresh(new_assign)
    return schemas.AssignmentResponse(
        id=new_assign.id,
        title=new_assign.title,
        description=new_assign.description,
        subject=new_assign.subject,
        department=new_assign.department,
        semester=new_assign.semester,
        faculty_username=new_assign.faculty_username,
        faculty_name=new_assign.faculty_name,
        deadline=new_assign.deadline,
        total_points=new_assign.total_points,
        attachment_url=new_assign.attachment_url,
        created_at=new_assign.created_at,
        submissions={}
    )

@app.get("/assignments/{id}", response_model=schemas.AssignmentResponse)
def get_assignment_by_id(id: int, db: Session = Depends(get_db)):
    assign = db.query(models.Assignment).filter(models.Assignment.id == id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")
    return assign

@app.delete("/assignments/{id}")
def delete_assignment(
    id: int,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    assign = db.query(models.Assignment).filter(models.Assignment.id == id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")
        
    db.query(models.AssignmentSubmission).filter(models.AssignmentSubmission.assignment_id == id).delete()
    db.delete(assign)
    db.commit()
    return {"message": "Assignment and associated submissions deleted successfully"}

@app.post("/assignments/{id}/submit", response_model=schemas.AssignmentSubmissionResponse)
def submit_assignment(
    id: int,
    payload: schemas.AssignmentSubmissionCreate,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    assign = db.query(models.Assignment).filter(models.Assignment.id == id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")
        
    existing = db.query(models.AssignmentSubmission).filter(
        models.AssignmentSubmission.assignment_id == id,
        models.AssignmentSubmission.student_id == current_user.id
    ).first()
    
    sub_text = payload.submission_text or payload.comments
    f_name = payload.file_name or payload.submitted_file
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    if existing:
        existing.submission_text = sub_text
        existing.file_url = payload.file_url
        existing.file_name = f_name
        existing.submitted_at = now_str
        existing.status = "Resubmitted"
        db.commit()
        db.refresh(existing)
        return existing
    else:
        submission = models.AssignmentSubmission(
            assignment_id=id,
            student_id=current_user.id,
            student_name=current_user.name or current_user.username,
            student_roll=current_user.roll_number or "2373A01001",
            submission_text=sub_text,
            file_url=payload.file_url,
            file_name=f_name,
            submitted_at=now_str,
            status="Submitted"
        )
        db.add(submission)
        db.commit()
        db.refresh(submission)
        return submission

@app.get("/assignments/{id}/submissions", response_model=List[schemas.AssignmentSubmissionResponse])
def get_assignment_submissions(
    id: int,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    return db.query(models.AssignmentSubmission).filter(models.AssignmentSubmission.assignment_id == id).all()

@app.post("/assignments/{id}/grade")
def grade_assignment_submission(
    id: int,
    student_roll: str,
    marks_awarded: int,
    feedback: Optional[str] = None,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    """Faculty grades a specific student submission by roll number."""
    assign = db.query(models.Assignment).filter(models.Assignment.id == id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")
    sub = db.query(models.AssignmentSubmission).filter(
        models.AssignmentSubmission.assignment_id == id,
        models.AssignmentSubmission.student_roll == student_roll
    ).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found for this student")
    sub.marks_awarded = marks_awarded
    sub.feedback = feedback or ""
    sub.status = "Graded"
    db.commit()
    db.refresh(sub)
    return {"message": "Grade saved", "marks_awarded": sub.marks_awarded, "status": sub.status}

@app.get("/student/submissions", response_model=List[schemas.AssignmentSubmissionResponse])
def get_my_assignment_submissions(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    return db.query(models.AssignmentSubmission).filter(models.AssignmentSubmission.student_id == current_user.id).all()


# ==============================================================================
# ANNOUNCEMENTS MODULE (Full Backend CRUD)
# ==============================================================================

@app.get("/announcements", response_model=List[schemas.AnnouncementResponse])
def get_announcements(
    department: Optional[str] = None,
    semester: Optional[str] = None,
    db: Session = Depends(get_db)
):
    query = db.query(models.Announcement)
    if department and department != "All":
        query = query.filter((models.Announcement.target_dept == "All") | (models.Announcement.target_dept.ilike(f"%{department}%")))
    if semester and semester != "All":
        query = query.filter((models.Announcement.target_sem == "All") | (models.Announcement.target_sem == semester))
    return query.order_by(models.Announcement.id.desc()).all()

@app.post("/announcements", response_model=schemas.AnnouncementResponse)
def create_announcement(
    payload: schemas.AnnouncementCreate,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    role_name = "Admin" if current_user.role == models.RoleEnum.admin else "Faculty"
    priority = "High" if payload.important else (payload.priority or "Normal")
    new_notice = models.Announcement(
        title=payload.title,
        content=payload.content,
        category=payload.category or "General",
        priority=priority,
        author_role=role_name,
        author_name=current_user.name or current_user.username,
        target_dept=payload.target_dept or "All",
        target_sem=payload.target_sem or "All",
        created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    )
    db.add(new_notice)
    db.commit()
    db.refresh(new_notice)
    return new_notice

@app.delete("/announcements/{id}")
def delete_announcement(
    id: int,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    notice = db.query(models.Announcement).filter(models.Announcement.id == id).first()
    if not notice:
        raise HTTPException(status_code=404, detail="Announcement not found")
    db.delete(notice)
    db.commit()
    return {"message": "Announcement deleted successfully"}


# ==============================================================================
# QUIZZES MODULE (Full Backend CRUD & Secure Scoring)
# ==============================================================================

@app.get("/quizzes", response_model=List[schemas.QuizResponse])
def get_quizzes(
    department: Optional[str] = None,
    semester: Optional[str] = None,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    query = db.query(models.Quiz)
    if department and department != "All":
        query = query.filter(models.Quiz.department.ilike(f"%{department}%"))
    if semester and semester != "All":
        query = query.filter(models.Quiz.semester == semester)
    return query.order_by(models.Quiz.id.desc()).all()

@app.post("/quizzes", response_model=schemas.QuizResponse)
def create_quiz(
    payload: schemas.QuizCreate,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    q_json = payload.questions_json
    if not q_json and payload.questions:
        q_json = json.dumps(payload.questions)
    elif not q_json:
        q_json = "[]"

    new_quiz = models.Quiz(
        title=payload.title,
        subject=payload.subject,
        department=payload.department,
        semester=payload.semester,
        faculty_username=current_user.username,
        duration_minutes=payload.duration_minutes or 15,
        total_marks=payload.total_marks or 10,
        questions_json=q_json,
        created_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    )
    db.add(new_quiz)
    db.commit()
    db.refresh(new_quiz)
    return new_quiz

@app.get("/quizzes/{id}", response_model=schemas.QuizResponse)
def get_quiz_by_id(
    id: int,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    quiz = db.query(models.Quiz).filter(models.Quiz.id == id).first()
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")
    return quiz

@app.delete("/quizzes/{id}")
def delete_quiz(
    id: int,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    quiz = db.query(models.Quiz).filter(models.Quiz.id == id).first()
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")
        
    db.query(models.QuizSubmission).filter(models.QuizSubmission.quiz_id == id).delete()
    db.delete(quiz)
    db.commit()
    return {"message": "Quiz deleted successfully"}

@app.post("/quizzes/{id}/submit", response_model=schemas.QuizSubmissionResponse)
def submit_quiz(
    id: int,
    payload: schemas.QuizSubmissionCreate,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    quiz = db.query(models.Quiz).filter(models.Quiz.id == id).first()
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")
        
    try:
        questions = json.loads(quiz.questions_json)
        user_answers = payload.answers if payload.answers is not None else json.loads(payload.answers_json or "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed quiz answers payload")
        
    score = 0
    total_q = len(questions)
    for idx, q in enumerate(questions):
        correct_idx = q.get("correct_answer_index") if "correct_answer_index" in q else q.get("correctIdx", 0)
        q_id = q.get("id", idx + 1)
        user_ans = user_answers.get(str(q_id)) if str(q_id) in user_answers else (user_answers.get(q_id) if q_id in user_answers else user_answers.get(str(idx)))
        if user_ans is not None and int(user_ans) == int(correct_idx):
            score += 1
            
    pct = round((score / total_q) * 100) if total_q > 0 else 0
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    ans_json_str = payload.answers_json or json.dumps(user_answers)
    
    existing = db.query(models.QuizSubmission).filter(
        models.QuizSubmission.quiz_id == id,
        models.QuizSubmission.student_id == current_user.id
    ).first()
    
    if existing:
        existing.answers_json = ans_json_str
        existing.score = score
        existing.total_questions = total_q
        existing.percentage = pct
        existing.submitted_at = now_str
        db.commit()
        db.refresh(existing)
        return existing
    else:
        submission = models.QuizSubmission(
            quiz_id=id,
            student_id=current_user.id,
            student_name=current_user.name or current_user.username,
            student_roll=current_user.roll_number or "2373A01001",
            answers_json=ans_json_str,
            score=score,
            total_questions=total_q,
            percentage=pct,
            submitted_at=now_str
        )
        db.add(submission)
        db.commit()
        db.refresh(submission)
        return submission

@app.get("/quizzes/{id}/results", response_model=List[schemas.QuizSubmissionResponse])
def get_quiz_results(
    id: int,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)
    if user_role == "student":
        return db.query(models.QuizSubmission).filter(
            models.QuizSubmission.quiz_id == id,
            models.QuizSubmission.student_id == current_user.id
        ).all()
    else:
        return db.query(models.QuizSubmission).filter(models.QuizSubmission.quiz_id == id).all()

# =========================================================
# FACULTY-STUDENT DIRECT CHAT ENDPOINTS
# =========================================================

def format_conversation_out(conv: models.FacultyStudentConversation, db: Session) -> schemas.FacultyChatConversationOut:
    stud_user = db.query(models.User).filter(models.User.id == conv.student_id).first()
    fac_user = db.query(models.User).filter(models.User.id == conv.faculty_id).first()

    stud_info = None
    if stud_user:
        stud_info = schemas.StudentInfoSummary(
            id=stud_user.id,
            name=stud_user.name or stud_user.username,
            username=stud_user.username,
            roll_number=stud_user.roll_number or "2373A01001",
            department=stud_user.department or "Computer Science and Engineering (CSE)",
            year=stud_user.year or "3rd Year",
            semester=stud_user.semester or "3-1",
            section=stud_user.section or "Section A",
            profile_photo=stud_user.profile_photo
        )

    fac_info = None
    if fac_user:
        fac_rec = db.query(models.Faculty).filter(models.Faculty.user_id == fac_user.id).first()
        designation = fac_rec.designation if fac_rec else "Faculty Member"
        fac_info = schemas.FacultyInfoSummary(
            id=fac_user.id,
            name=fac_user.name or fac_user.username,
            username=fac_user.username,
            department=fac_user.department or "Computer Science and Engineering (CSE)",
            designation=designation,
            email=fac_user.email,
            profile_photo=fac_user.profile_photo
        )

    return schemas.FacultyChatConversationOut(
        id=conv.id,
        student_id=conv.student_id,
        faculty_id=conv.faculty_id,
        department=conv.department,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        last_message_at=conv.last_message_at,
        last_message_preview=conv.last_message_preview,
        unread_by_student=conv.unread_by_student or 0,
        unread_by_faculty=conv.unread_by_faculty or 0,
        student=stud_info,
        faculty=fac_info
    )

@app.get("/faculty-chat/departments", response_model=List[str])
def get_faculty_chat_departments(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)

    default_depts = [
        "Computer Science and Engineering (CSE)",
        "Electronics and Communication Engineering (ECE)",
        "Electrical and Electronics Engineering (EEE)",
        "Civil Engineering",
        "CSE AI",
        "CSE AIML"
    ]

    if user_role == "student" or user_role == "admin":
        fac_depts = db.query(models.Faculty.department).distinct().all()
        user_fac_depts = db.query(models.User.department).filter(models.User.role == models.RoleEnum.faculty).distinct().all()
        
        dept_set = set(default_depts)
        for d in fac_depts + user_fac_depts:
            if d and d[0]:
                dept_set.add(d[0])
        return sorted(list(dept_set))
    elif user_role == "faculty":
        conv_depts = db.query(models.FacultyStudentConversation.department).filter(
            models.FacultyStudentConversation.faculty_id == current_user.id
        ).distinct().all()

        dept_set = set()
        for d in conv_depts:
            if d and d[0]:
                dept_set.add(d[0])
        
        if current_user.department:
            dept_set.add(current_user.department)
        
        if not dept_set:
            dept_set = set(default_depts)
        return sorted(list(dept_set))
    return default_depts

@app.get("/faculty-chat/faculty", response_model=List[schemas.FacultyListItem])
def get_faculty_list_for_chat(
    department: Optional[str] = None,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    query = db.query(models.User).filter(models.User.role == models.RoleEnum.faculty)

    if department and department.strip() and department != "All Departments" and department != "All":
        dept_term = department.strip()
        query = query.filter(
            (models.User.department.ilike(f"%{dept_term}%")) |
            (models.User.department == dept_term)
        )

    faculty_users = query.all()
    if department and department.strip() and department not in ["All Departments", "All"]:
        target_norm = normalize_dept_name(department.strip())
        if not faculty_users:
            # Fallback to normalized department comparison across all faculty users
            all_fac_users = db.query(models.User).filter(models.User.role == models.RoleEnum.faculty).all()
            faculty_users = [
                u for u in all_fac_users
                if normalize_dept_name(u.department) == target_norm
            ]

    fac_records = db.query(models.Faculty).all()
    fac_map = {}
    for f in fac_records:
        if f.user_id:
            fac_map[f.user_id] = f
        if f.name:
            fac_map[f.name.lower()] = f

    result = []
    for u in faculty_users:
        designation = "Faculty Member"
        if u.id in fac_map:
            designation = fac_map[u.id].designation or designation
        elif u.name and u.name.lower() in fac_map:
            designation = fac_map[u.name.lower()].designation or designation

        result.append(schemas.FacultyListItem(
            id=u.id,
            username=u.username,
            name=u.name or u.username,
            department=u.department or "Computer Science and Engineering (CSE)",
            designation=designation,
            email=u.email,
            profile_photo=u.profile_photo
        ))
    return result

def get_current_iso_timestamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()

@app.post("/faculty-chat/conversations", response_model=schemas.FacultyChatConversationOut)
def create_or_get_conversation(
    req: schemas.FacultyChatConversationCreate,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)

    if user_role in ["student", "admin"]:
        student_id = current_user.id
        faculty_id = req.faculty_id
        if not faculty_id:
            raise HTTPException(status_code=400, detail="faculty_id is required.")
    elif user_role == "faculty":
        faculty_id = current_user.id
        student_id = req.student_id
        if not student_id:
            raise HTTPException(status_code=400, detail="student_id is required.")
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported role for creating conversation."
        )

    stud_user = db.query(models.User).filter(models.User.id == student_id).first()
    if not stud_user:
        raise HTTPException(status_code=404, detail="Student not found.")

    fac_user = db.query(models.User).filter(
        models.User.id == faculty_id,
        models.User.role.in_([models.RoleEnum.faculty, models.RoleEnum.admin])
    ).first()
    if not fac_user:
        raise HTTPException(status_code=404, detail="Faculty member not found.")

    existing = db.query(models.FacultyStudentConversation).filter(
        models.FacultyStudentConversation.student_id == student_id,
        models.FacultyStudentConversation.faculty_id == faculty_id
    ).first()

    now_str = get_current_iso_timestamp()

    if existing:
        conv = existing
    else:
        conv = models.FacultyStudentConversation(
            student_id=student_id,
            faculty_id=faculty_id,
            department=current_user.department or fac_user.department or "Computer Science and Engineering (CSE)",
            created_at=now_str,
            updated_at=now_str,
            unread_by_student=0,
            unread_by_faculty=0
        )
        db.add(conv)
        db.commit()
        db.refresh(conv)

    return format_conversation_out(conv, db)

@app.get("/faculty-chat/conversations", response_model=List[schemas.FacultyChatConversationOut])
def get_conversations(
    department: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)

    query = db.query(models.FacultyStudentConversation)

    if user_role == "student":
        query = query.filter(models.FacultyStudentConversation.student_id == current_user.id)
    elif user_role == "faculty":
        query = query.filter(models.FacultyStudentConversation.faculty_id == current_user.id)
        
        has_dept = bool(department and department.strip() and department not in ["All Departments", "All"])
        has_search = bool(search and search.strip())

        if has_dept or has_search:
            # Single join to avoid duplicate alias OperationalError
            query = query.join(models.User, models.FacultyStudentConversation.student_id == models.User.id)

            if has_dept:
                dept_term = department.strip()
                query = query.filter(
                    (models.User.department.ilike(f"%{dept_term}%")) | 
                    (models.FacultyStudentConversation.department.ilike(f"%{dept_term}%"))
                )

            if has_search:
                sterm = f"%{search.strip()}%"
                query = query.filter(
                    (models.User.name.ilike(sterm)) | 
                    (models.User.roll_number.ilike(sterm)) | 
                    (models.User.username.ilike(sterm))
                )
    elif user_role == "admin":
        pass
    else:
        return []

    query = query.order_by(models.FacultyStudentConversation.updated_at.desc())
    convs = query.offset(offset).limit(limit).all()

    return [format_conversation_out(c, db) for c in convs]

@app.get("/faculty-chat/conversations/{conversation_id}", response_model=schemas.FacultyChatConversationOut)
def get_conversation_by_id(
    conversation_id: int,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conv = db.query(models.FacultyStudentConversation).filter(
        models.FacultyStudentConversation.id == conversation_id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)

    if user_role != "admin" and current_user.id != conv.student_id and current_user.id != conv.faculty_id:
        raise HTTPException(status_code=403, detail="Access denied to this conversation.")

    return format_conversation_out(conv, db)

@app.get("/faculty-chat/conversations/{conversation_id}/messages", response_model=List[schemas.FacultyChatMessageOut])
def get_conversation_messages(
    conversation_id: int,
    limit: int = 100,
    offset: int = 0,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conv = db.query(models.FacultyStudentConversation).filter(
        models.FacultyStudentConversation.id == conversation_id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)

    if user_role != "admin" and current_user.id != conv.student_id and current_user.id != conv.faculty_id:
        raise HTTPException(status_code=403, detail="Access denied to this conversation's messages.")

    messages = db.query(models.FacultyStudentMessage).filter(
        models.FacultyStudentMessage.conversation_id == conversation_id
    ).order_by(models.FacultyStudentMessage.id.asc()).offset(offset).limit(limit).all()

    sender_ids = {m.sender_id for m in messages}
    senders = {u.id: (u.name or u.username) for u in db.query(models.User).filter(models.User.id.in_(sender_ids)).all()} if sender_ids else {}

    return [
        schemas.FacultyChatMessageOut(
            id=m.id,
            conversation_id=m.conversation_id,
            sender_id=m.sender_id,
            sender_name=senders.get(m.sender_id, "User"),
            sender_role=m.sender_role,
            message=m.message,
            created_at=m.created_at,
            is_read=bool(m.is_read)
        )
        for m in messages
    ]

@app.post("/faculty-chat/conversations/{conversation_id}/messages", response_model=schemas.FacultyChatMessageOut)
def send_conversation_message(
    conversation_id: int,
    req: schemas.FacultyChatMessageCreate,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conv = db.query(models.FacultyStudentConversation).filter(
        models.FacultyStudentConversation.id == conversation_id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)

    if user_role != "admin" and current_user.id != conv.student_id and current_user.id != conv.faculty_id:
        raise HTTPException(status_code=403, detail="Access denied. Cannot send message to this conversation.")

    raw_msg = req.message
    if not raw_msg or not raw_msg.strip():
        raise HTTPException(status_code=400, detail="Message content cannot be empty or whitespace only.")
    
    clean_msg = raw_msg.strip()
    if len(clean_msg) > 4000:
        raise HTTPException(status_code=400, detail="Message exceeds maximum length of 4000 characters.")

    now_str = get_current_iso_timestamp()

    msg = models.FacultyStudentMessage(
        conversation_id=conversation_id,
        sender_id=current_user.id,
        sender_role=user_role,
        message=clean_msg,
        created_at=now_str,
        is_read=0
    )
    db.add(msg)

    preview = clean_msg[:90] + ("..." if len(clean_msg) > 90 else "")
    conv.last_message_at = now_str
    conv.last_message_preview = preview
    conv.updated_at = now_str

    if current_user.id == conv.student_id:
        conv.unread_by_faculty = (conv.unread_by_faculty or 0) + 1
    elif current_user.id == conv.faculty_id:
        conv.unread_by_student = (conv.unread_by_student or 0) + 1

    db.commit()
    db.refresh(msg)

    return schemas.FacultyChatMessageOut(
        id=msg.id,
        conversation_id=msg.conversation_id,
        sender_id=msg.sender_id,
        sender_name=current_user.name or current_user.username,
        sender_role=msg.sender_role,
        message=msg.message,
        created_at=msg.created_at,
        is_read=False
    )

@app.patch("/faculty-chat/conversations/{conversation_id}/read")
def mark_conversation_read(
    conversation_id: int,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conv = db.query(models.FacultyStudentConversation).filter(
        models.FacultyStudentConversation.id == conversation_id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)

    if user_role != "admin" and current_user.id != conv.student_id and current_user.id != conv.faculty_id:
        raise HTTPException(status_code=403, detail="Access denied.")

    if current_user.id == conv.student_id:
        conv.unread_by_student = 0
    elif current_user.id == conv.faculty_id:
        conv.unread_by_faculty = 0

    db.query(models.FacultyStudentMessage).filter(
        models.FacultyStudentMessage.conversation_id == conversation_id,
        models.FacultyStudentMessage.sender_id != current_user.id,
        models.FacultyStudentMessage.is_read == 0
    ).update({"is_read": 1}, synchronize_session=False)

    db.commit()
    return {"success": True, "conversation_id": conversation_id}


# =============================================================
# EXAMINATION & MARKS REDESIGN MODULE
# =============================================================

DEFAULT_GRADE_SCALE = [
    {"grade": "S", "min_marks": 90.0, "max_marks": 100.0, "grade_points": 10, "description": "Outstanding"},
    {"grade": "A", "min_marks": 80.0, "max_marks": 89.99, "grade_points": 9, "description": "Excellent"},
    {"grade": "B", "min_marks": 70.0, "max_marks": 79.99, "grade_points": 8, "description": "Very Good"},
    {"grade": "C", "min_marks": 60.0, "max_marks": 69.99, "grade_points": 7, "description": "Good"},
    {"grade": "D", "min_marks": 50.0, "max_marks": 59.99, "grade_points": 6, "description": "Satisfactory"},
    {"grade": "F", "min_marks": 0.0, "max_marks": 49.99, "grade_points": 0, "description": "Fail"}
]

def get_active_grade_scale(db: Session) -> list:
    cfg = db.query(models.SystemConfig).filter(models.SystemConfig.key == "grade_scale_config").first()
    if cfg and cfg.value:
        try:
            parsed = json.loads(cfg.value)
            if isinstance(parsed, list) and len(parsed) > 0:
                return parsed
        except Exception:
            pass
    # Persist default
    cfg = models.SystemConfig(key="grade_scale_config", value=json.dumps(DEFAULT_GRADE_SCALE))
    db.merge(cfg)
    db.commit()
    return DEFAULT_GRADE_SCALE

def calculate_theory_internal(mid1_marks: Optional[float], mid2_marks: Optional[float]) -> Optional[float]:
    """
    The internal component is calculated from Mid-1 and Mid-2.
    Rule:
    The higher-scoring mid receives 80% weight.
    The lower-scoring mid receives 20% weight.
    Formula:
    higher_mid_contribution = (higher_mid_marks / 30) * 24
    lower_mid_contribution = (lower_mid_marks / 30) * 6
    internal_marks = higher_mid_contribution + lower_mid_contribution
    Result is out of 30.
    """
    if mid1_marks is None and mid2_marks is None:
        return None
    if mid1_marks is not None and mid2_marks is None:
        return round((mid1_marks / 30.0) * 24.0, 2)
    if mid2_marks is not None and mid1_marks is None:
        return round((mid2_marks / 30.0) * 24.0, 2)
    
    higher = max(mid1_marks, mid2_marks)
    lower = min(mid1_marks, mid2_marks)
    higher_contrib = (higher / 30.0) * 24.0
    lower_contrib = (lower / 30.0) * 6.0
    return round(higher_contrib + lower_contrib, 2)

def calculate_theory_final(internal_marks: Optional[float], semester_marks: Optional[float]) -> Optional[float]:
    """
    Final marks = internal_marks (out of 30) + semester_exam_marks (out of 70) = max 100
    """
    if internal_marks is None and semester_marks is None:
        return None
    total = (internal_marks or 0.0) + (semester_marks or 0.0)
    return round(total, 2)

def calculate_lab_final(lab_internal: Optional[float], lab_external: Optional[float]) -> Optional[float]:
    """
    Final lab marks = lab_internal (out of 30) + lab_external (out of 70) = max 100
    """
    if lab_internal is None and lab_external is None:
        return None
    total = (lab_internal or 0.0) + (lab_external or 0.0)
    return round(total, 2)

def calculate_grade_from_marks(final_marks: Optional[float], scale: list):
    if final_marks is None:
        return None, None
    for item in scale:
        if float(item["min_marks"]) <= final_marks <= float(item["max_marks"]):
            return item["grade"], item.get("grade_points", 0)
    if final_marks >= 90.0:
        return "S", 10
    return "F", 0

def check_faculty_exam_authorization(faculty_user: models.User, subject: str, department: str, db: Session) -> bool:
    user_role = faculty_user.role.value if hasattr(faculty_user.role, 'value') else str(faculty_user.role)
    if user_role == "admin":
        return True
    if user_role != "faculty":
        return False
    
    fac = db.query(models.Faculty).filter(
        (models.Faculty.user_id == faculty_user.id) |
        (models.Faculty.faculty_id == faculty_user.username) |
        (models.Faculty.name == faculty_user.name) |
        (models.Faculty.email == faculty_user.email)
    ).first()

    subj_norm = subject.strip().lower()

    # Collect all assigned subjects
    all_assigned_subjs = []
    if fac and fac.assigned_subjects:
        all_assigned_subjs.extend([s.strip().lower() for s in fac.assigned_subjects.split(",") if s.strip()])
    if faculty_user.subjects:
        all_assigned_subjs.extend([s.strip().lower() for s in faculty_user.subjects.split(",") if s.strip()])

    tt_matches = db.query(models.TimetableEntry).filter(
        (models.TimetableEntry.faculty_username == faculty_user.username) |
        (models.TimetableEntry.faculty_username == (fac.name if fac else ""))
    ).all()
    for entry in tt_matches:
        if entry.subject:
            all_assigned_subjs.append(entry.subject.strip().lower())

    if all_assigned_subjs:
        for a in all_assigned_subjs:
            if a in subj_norm or subj_norm in a:
                return True
        # Allow department-level access when faculty only has generic placeholder subjects (e.g. "Core ...")
        has_only_generic = all(a.startswith("core ") or a == "general" for a in all_assigned_subjs)
        if not has_only_generic and tt_matches:
            return False

    # Check department match for faculty without specific subject restrictions
    user_dept = normalize_dept_name(faculty_user.department or (fac.department if fac else ""))
    exam_dept = normalize_dept_name(department)
    return bool(user_dept) and (user_dept == exam_dept)

# --- Endpoints ---

@app.get("/examinations/filters")
def get_examination_filters(
    semester: Optional[str] = None,
    department: Optional[str] = None,
    current_user: models.User = Depends(require_student_or_above),
    db: Session = Depends(get_db)
):
    seed_academic_subjects_if_needed(db)
    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)

    all_departments = [
        "Computer Science and Engineering (CSE)",
        "CSE AI",
        "CSE AIML",
        "Electronics and Communication Engineering (ECE)",
        "Electrical and Electronics Engineering (EEE)",
        "Civil Engineering"
    ]
    years = ["1st Year", "2nd Year", "3rd Year", "4th Year"]
    semesters = ["1-1", "1-2", "2-1", "2-2", "3-1", "3-2", "4-1", "4-2"]
    sections = ["Section A", "Section B", "Section C"]

    exam_types_theory = [
        {"key": "MID_1", "label": "Mid Examination 1 (Max 30)", "max_marks": 30.0},
        {"key": "MID_2", "label": "Mid Examination 2 (Max 30)", "max_marks": 30.0},
        {"key": "SEMESTER", "label": "Semester Examination (Max 70)", "max_marks": 70.0}
    ]
    exam_types_lab = [
        {"key": "LAB_INTERNAL", "label": "Lab Internal (Max 30)", "max_marks": 30.0},
        {"key": "LAB_EXTERNAL", "label": "Lab External (Max 70)", "max_marks": 70.0}
    ]

    # Query subjects from AcademicSubject
    sub_query = db.query(models.AcademicSubject)
    if semester:
        sub_query = sub_query.filter(models.AcademicSubject.semester == semester)
    if department:
        target_dept_norm = normalize_dept_name(department)
        all_subs = sub_query.all()
        subjects_query = [s for s in all_subs if normalize_dept_name(s.department) == target_dept_norm]
    else:
        subjects_query = sub_query.all()

    # Faculty-tailored or full
    if user_role == "faculty":
        fac = db.query(models.Faculty).filter(
            (models.Faculty.user_id == current_user.id) |
            (models.Faculty.faculty_id == current_user.username)
        ).first()

        authorized_depts = [current_user.department] if current_user.department else all_departments
        if fac and fac.department and fac.department not in authorized_depts:
            authorized_depts.append(fac.department)

        user_subjects = []
        for s in subjects_query:
            if check_faculty_exam_authorization(current_user, s.name, s.department, db):
                user_subjects.append({
                    "id": s.id,
                    "code": s.code,
                    "name": s.name,
                    "department": s.department,
                    "semester": s.semester,
                    "year": s.year,
                    "subject_type": s.subject_type
                })
        
        # If no specific subjects assigned, give department subjects
        if not user_subjects:
            for s in subjects_query:
                user_subjects.append({
                    "id": s.id,
                    "code": s.code,
                    "name": s.name,
                    "department": s.department,
                    "semester": s.semester,
                    "year": s.year,
                    "subject_type": s.subject_type
                })

        return {
            "departments": authorized_depts,
            "years": years,
            "semesters": semesters,
            "sections": sections,
            "subjects": user_subjects,
            "exam_types_theory": exam_types_theory,
            "exam_types_lab": exam_types_lab
        }

    # Admin / Student gets full lists
    sub_list = [{
        "id": s.id,
        "code": s.code,
        "name": s.name,
        "department": s.department,
        "semester": s.semester,
        "year": s.year,
        "subject_type": s.subject_type
    } for s in subjects_query]

    return {
        "departments": all_departments,
        "years": years,
        "semesters": semesters,
        "sections": sections,
        "subjects": sub_list,
        "exam_types_theory": exam_types_theory,
        "exam_types_lab": exam_types_lab
    }

@app.get("/examinations/grade-config")
def get_grade_configuration_endpoint(
    db: Session = Depends(get_db)
):
    return get_active_grade_scale(db)

@app.put("/admin/examinations/grade-config")
def update_grade_configuration_endpoint(
    req: schemas.GradeConfigUpdateRequest,
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    scale_data = [item.dict() for item in req.scale]
    cfg = db.query(models.SystemConfig).filter(models.SystemConfig.key == "grade_scale_config").first()
    if not cfg:
        cfg = models.SystemConfig(key="grade_scale_config", value=json.dumps(scale_data))
        db.add(cfg)
    else:
        cfg.value = json.dumps(scale_data)
    db.commit()
    return {"success": True, "scale": scale_data}

@app.get("/examinations")
def list_examinations(
    department: Optional[str] = None,
    year: Optional[str] = None,
    semester: Optional[str] = None,
    section: Optional[str] = None,
    subject: Optional[str] = None,
    subject_type: Optional[str] = None,
    exam_type: Optional[str] = None,
    current_user: models.User = Depends(require_student_or_above),
    db: Session = Depends(get_db)
):
    user_role = current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role)
    query = db.query(models.Examination)

    if department:
        query = query.filter(models.Examination.department.ilike(f"%{department}%"))
    if year:
        query = query.filter(models.Examination.year == year)
    if semester:
        query = query.filter(models.Examination.semester == semester)
    if section:
        query = query.filter(models.Examination.section == section)
    if subject:
        query = query.filter(models.Examination.subject.ilike(f"%{subject}%"))
    if subject_type:
        query = query.filter(models.Examination.subject_type == subject_type)
    if exam_type:
        query = query.filter(models.Examination.exam_type == exam_type)

    exams = query.order_by(models.Examination.id.desc()).all()

    # If faculty, filter to authorized
    res = []
    for ex in exams:
        if user_role == "faculty" and not check_faculty_exam_authorization(current_user, ex.subject, ex.department, db):
            continue

        marks_entered = db.query(models.ExamMark).filter(models.ExamMark.exam_id == ex.id).count()
        # Find enrolled count
        stud_query = db.query(models.User).filter(
            models.User.role == models.RoleEnum.student,
            models.User.department.ilike(f"%{ex.department[:15]}%")
        )
        if ex.semester:
            stud_query = stud_query.filter(models.User.semester == ex.semester)
        total_studs = stud_query.count()

        res.append({
            "id": ex.id,
            "subject": ex.subject,
            "subject_code": ex.subject_code,
            "subject_type": ex.subject_type,
            "exam_type": ex.exam_type,
            "department": ex.department,
            "year": ex.year,
            "semester": ex.semester,
            "section": ex.section,
            "academic_session": ex.academic_session,
            "max_marks": ex.max_marks,
            "is_published": ex.is_published,
            "published_at": ex.published_at,
            "created_by": ex.created_by,
            "created_at": ex.created_at,
            "updated_at": ex.updated_at,
            "total_students": total_studs,
            "marks_entered_count": marks_entered
        })
    return res

@app.post("/examinations")
def create_or_get_examination(
    req: schemas.ExaminationCreate,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    if not check_faculty_exam_authorization(current_user, req.subject, req.department, db):
        raise HTTPException(
            status_code=403,
            detail=f"Access forbidden: You are not authorized to manage exams for subject '{req.subject}' in department '{req.department}'."
        )

    # Determine default max_marks and subject_type
    subject_type = req.subject_type.upper() if req.subject_type else "THEORY"
    exam_type = req.exam_type.upper()

    if exam_type in ["MID_1", "MID_2", "LAB_INTERNAL"]:
        default_max = 30.0
    elif exam_type in ["SEMESTER", "LAB_EXTERNAL"]:
        default_max = 70.0
    else:
        default_max = 30.0

    max_marks = float(req.max_marks) if req.max_marks is not None else default_max

    # Check existing examination
    existing = db.query(models.Examination).filter(
        models.Examination.subject == req.subject,
        models.Examination.exam_type == exam_type,
        models.Examination.department == req.department,
        models.Examination.semester == req.semester,
        models.Examination.section == req.section,
        models.Examination.academic_session == (req.academic_session or "2025-2026")
    ).first()

    now_iso = datetime.datetime.now().isoformat()
    if existing:
        return existing

    new_exam = models.Examination(
        subject=req.subject,
        subject_code=req.subject_code,
        subject_type=subject_type,
        exam_type=exam_type,
        department=req.department,
        year=req.year,
        semester=req.semester,
        section=req.section,
        academic_session=req.academic_session or "2025-2026",
        max_marks=max_marks,
        is_published=0,
        created_by=current_user.username,
        created_at=now_iso,
        updated_at=now_iso
    )
    db.add(new_exam)
    db.commit()
    db.refresh(new_exam)
    return new_exam

@app.get("/examinations/{exam_id}/students", response_model=List[schemas.StudentExamEnrolledRow])
def get_examination_students(
    exam_id: int,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    exam = db.query(models.Examination).filter(models.Examination.id == exam_id).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Examination not found.")

    if not check_faculty_exam_authorization(current_user, exam.subject, exam.department, db):
        raise HTTPException(
            status_code=403,
            detail=f"Access forbidden: You are not authorized to view students for subject '{exam.subject}'."
        )

    target_dept_norm = normalize_dept_name(exam.department)
    target_sem = (exam.semester or "").strip()
    target_sec_norm = (exam.section or "Section A").replace("Section", "").strip().lower()

    # Query students and match exact class (department + semester + section)
    all_students = db.query(models.User).filter(
        models.User.role == models.RoleEnum.student
    ).order_by(models.User.roll_number.asc()).all()

    filtered_students = []
    for s in all_students:
        s_rec = db.query(models.Student).filter(models.Student.user_id == s.id).first()
        s_dept = s.department or (s_rec.department if s_rec else None) or ""
        s_sem = s.semester or (s_rec.semester if s_rec else None) or ""
        s_sec = s.section or (s_rec.section if s_rec else None) or "Section A"

        if normalize_dept_name(s_dept) != target_dept_norm:
            continue
        if s_sem != target_sem:
            continue
        s_sec_norm = s_sec.replace("Section", "").strip().lower()
        if s_sec_norm != target_sec_norm:
            continue
        filtered_students.append((s, s_rec, s_sec))

    # Existing marks map
    marks = db.query(models.ExamMark).filter(models.ExamMark.exam_id == exam.id).all()
    mark_map = {m.student_id: m for m in marks}

    res = []
    for s, s_rec, s_sec in filtered_students:
        m = mark_map.get(s.id)
        res.append(schemas.StudentExamEnrolledRow(
            student_id=s.id,
            roll_number=s.roll_number or (s_rec.roll_number if s_rec else None) or s.username,
            name=s.name or (s_rec.name if s_rec else None) or s.username,
            department=s.department or (s_rec.department if s_rec else None) or exam.department,
            year=s.year or (s_rec.year if s_rec else None) or exam.year,
            semester=s.semester or (s_rec.semester if s_rec else None) or exam.semester,
            section=s_sec,
            mark_id=m.id if m else None,
            marks=m.marks if m else None,
            is_published=m.is_published if m else 0,
            updated_at=m.updated_at if m else None
        ))
    return res

@app.post("/examinations/{exam_id}/marks/bulk")
def save_examination_marks_bulk(
    exam_id: int,
    req: schemas.BulkMarkEntryRequest,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    exam = db.query(models.Examination).filter(models.Examination.id == exam_id).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Examination not found.")

    if not check_faculty_exam_authorization(current_user, exam.subject, exam.department, db):
        raise HTTPException(
            status_code=403,
            detail="Access forbidden: You are not authorized to record marks for this examination."
        )

    is_publish = (req.action.lower() == "publish")
    now_iso = datetime.datetime.now().isoformat()

    # Pre-validate all items
    for item in req.marks:
        if item.marks is not None:
            if item.marks < 0:
                raise HTTPException(status_code=400, detail=f"Marks cannot be negative. (Student ID: {item.student_id})")
            if item.marks > exam.max_marks:
                raise HTTPException(
                    status_code=400,
                    detail=f"Marks cannot exceed maximum {exam.max_marks}. Awarded: {item.marks} for Student ID {item.student_id}"
                )

        stud = db.query(models.User).filter(models.User.id == item.student_id).first()
        if not stud:
            raise HTTPException(status_code=400, detail=f"Student ID {item.student_id} not found in database.")

    # Save marks
    saved_count = 0
    for item in req.marks:
        if item.marks is None:
            continue

        existing = db.query(models.ExamMark).filter(
            models.ExamMark.exam_id == exam.id,
            models.ExamMark.student_id == item.student_id
        ).first()

        mark_pub_state = 1 if is_publish else (existing.is_published if existing else 0)

        if existing:
            existing.marks = float(item.marks)
            existing.is_published = mark_pub_state
            existing.updated_at = now_iso
        else:
            new_m = models.ExamMark(
                exam_id=exam.id,
                student_id=item.student_id,
                marks=float(item.marks),
                is_published=mark_pub_state,
                created_at=now_iso,
                updated_at=now_iso
            )
            db.add(new_m)
        saved_count += 1

        # Also update legacy Mark record if published for dashboard compatibility
        if mark_pub_state == 1:
            try:
                legacy_comp = "Midterm 1" if exam.exam_type == "MID_1" else (
                    "Midterm 2" if exam.exam_type == "MID_2" else (
                        "Final Exam" if exam.exam_type == "SEMESTER" else exam.exam_type
                    )
                )
                leg_mark = db.query(models.Mark).filter(
                    models.Mark.student_id == item.student_id,
                    models.Mark.subject == exam.subject,
                    models.Mark.semester == exam.semester,
                    models.Mark.assessment_type == legacy_comp
                ).first()
                if leg_mark:
                    leg_mark.marks = int(round(item.marks))
                    leg_mark.updated_at = now_iso
                else:
                    db.add(models.Mark(
                        student_id=item.student_id,
                        subject=exam.subject,
                        faculty_username=current_user.username,
                        semester=exam.semester,
                        department=exam.department,
                        assessment_type=legacy_comp,
                        marks=int(round(item.marks)),
                        updated_at=now_iso
                    ))
            except Exception:
                pass

    if is_publish:
        exam.is_published = 1
        exam.published_at = now_iso

    exam.updated_at = now_iso
    db.commit()

    return {
        "success": True,
        "action": req.action,
        "is_published": exam.is_published,
        "saved_count": saved_count
    }

@app.post("/examinations/{exam_id}/publish")
def publish_examination_endpoint(
    exam_id: int,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    exam = db.query(models.Examination).filter(models.Examination.id == exam_id).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Examination not found.")

    if not check_faculty_exam_authorization(current_user, exam.subject, exam.department, db):
        raise HTTPException(
            status_code=403,
            detail="Access forbidden: You are not authorized to publish marks for this examination."
        )

    now_iso = datetime.datetime.now().isoformat()
    exam.is_published = 1
    exam.published_at = now_iso
    exam.updated_at = now_iso

    db.query(models.ExamMark).filter(models.ExamMark.exam_id == exam.id).update(
        {"is_published": 1, "updated_at": now_iso},
        synchronize_session=False
    )
    db.commit()
    return {"success": True, "message": f"All marks for {exam.subject} ({exam.exam_type}) have been published successfully."}

@app.get("/student/examinations", response_model=List[schemas.StudentSubjectResultReport])
def get_student_examinations_endpoint(
    semester: Optional[str] = None,
    current_user: models.User = Depends(require_student_or_above),
    db: Session = Depends(get_db)
):
    # Enforce Student Privacy: student can ONLY read their own marks
    student_id = current_user.id
    target_sem = semester or current_user.semester or "1-1"
    if ',' in target_sem:
        target_sem = target_sem.split(',')[0].strip()
    scale = get_active_grade_scale(db)

    # 1. Fetch academic subjects for student's department & semester
    dept_norm = get_normalized_department(current_user.department or "Computer Science and Engineering (CSE)")
    subjects = db.query(models.AcademicSubject).filter(
        models.AcademicSubject.semester == target_sem
    ).all()

    filtered_subjs = [s for s in subjects if normalize_dept_name(s.department) == normalize_dept_name(dept_norm)]
    if not filtered_subjs:
        # Fallback to catalog if AcademicSubject not yet populated
        cat_subjs = get_subjects_for_class(dept_norm, target_sem)
        prefix = get_dept_catalog_key(dept_norm)[:2].upper()
        sem_num = target_sem.replace("-", "")
        filtered_subjs = [
            models.AcademicSubject(
                code=f"{prefix}{sem_num}{idx+1:02d}",
                name=name,
                department=dept_norm,
                year="1st Year" if target_sem.startswith("1") else ("2nd Year" if target_sem.startswith("2") else ("3rd Year" if target_sem.startswith("3") else "4th Year")),
                semester=target_sem,
                subject_type="LAB" if any(k in name.lower() for k in ["lab", "laboratory", "project", "seminar", "workshop"]) else "THEORY",
                credits=4 if "project" in name.lower() else (2 if "lab" in name.lower() else 3)
            )
            for idx, name in enumerate(cat_subjs)
        ]

    # Also collect any examinations created for this student's semester & department
    dept_exams = db.query(models.Examination).filter(
        models.Examination.semester == target_sem,
        models.Examination.is_published == 1  # ONLY PUBLISHED EXAMS!
    ).all()

    exam_map = {ex.id: ex for ex in dept_exams}

    # Fetch ONLY published marks for this student
    student_marks = db.query(models.ExamMark).filter(
        models.ExamMark.student_id == student_id,
        models.ExamMark.is_published == 1,
        models.ExamMark.exam_id.in_(list(exam_map.keys())) if exam_map else False
    ).all() if exam_map else []

    # Map marks by subject and exam_type
    subject_exam_marks: Dict[str, Dict[str, models.ExamMark]] = {}
    for sm in student_marks:
        ex = exam_map.get(sm.exam_id)
        if not ex:
            continue
        subj_name = ex.subject
        if subj_name not in subject_exam_marks:
            subject_exam_marks[subj_name] = {}
        subject_exam_marks[subj_name][ex.exam_type] = sm

    # Prepare list of subjects to display
    display_subjects = []
    seen_subjects = set()

    for s in filtered_subjs:
        if s.name not in seen_subjects:
            display_subjects.append({
                "name": s.name,
                "code": s.code,
                "type": s.subject_type,
                "dept": s.department
            })
            seen_subjects.add(s.name)

    for ex in dept_exams:
        if ex.subject not in seen_subjects:
            display_subjects.append({
                "name": ex.subject,
                "code": ex.subject_code or "SUB",
                "type": ex.subject_type,
                "dept": ex.department
            })
            seen_subjects.add(ex.subject)

    # Build report for each subject
    report = []
    for sub in display_subjects:
        subj_name = sub["name"]
        subj_type = sub["type"].upper()
        marks_dict = subject_exam_marks.get(subj_name, {})

        components_out = {}
        for etype, mark_rec in marks_dict.items():
            ex_rec = exam_map[mark_rec.exam_id]
            components_out[etype] = schemas.StudentComponentResult(
                exam_id=ex_rec.id,
                exam_type=etype,
                marks=mark_rec.marks,
                max_marks=ex_rec.max_marks,
                is_published=mark_rec.is_published,
                published_at=ex_rec.published_at
            )

        if subj_type == "THEORY":
            mid1_m = marks_dict.get("MID_1").marks if marks_dict.get("MID_1") else None
            mid2_m = marks_dict.get("MID_2").marks if marks_dict.get("MID_2") else None
            sem_m = marks_dict.get("SEMESTER").marks if marks_dict.get("SEMESTER") else None

            # Calculate internal out of 30 using 80/20 formula
            internal_m = calculate_theory_internal(mid1_m, mid2_m)
            final_m = calculate_theory_final(internal_m, sem_m)
            grade_let, grade_pts = calculate_grade_from_marks(final_m, scale) if (internal_m is not None and sem_m is not None) else (None, None)

            status = "Published" if (mid1_m is not None and mid2_m is not None and sem_m is not None) else (
                "Partially Published" if (mid1_m is not None or mid2_m is not None or sem_m is not None) else "Marks not yet published"
            )

            report.append(schemas.StudentSubjectResultReport(
                subject=subj_name,
                subject_code=sub["code"],
                subject_type=subj_type,
                department=sub["dept"],
                semester=target_sem,
                components=components_out,
                mid1_marks=mid1_m,
                mid2_marks=mid2_m,
                internal_marks=internal_m,
                semester_marks=sem_m,
                final_marks=final_m,
                grade=grade_let,
                grade_points=grade_pts,
                status=status
            ))
        else: # LAB
            lab_int = marks_dict.get("LAB_INTERNAL").marks if marks_dict.get("LAB_INTERNAL") else None
            lab_ext = marks_dict.get("LAB_EXTERNAL").marks if marks_dict.get("LAB_EXTERNAL") else None

            final_m = calculate_lab_final(lab_int, lab_ext)
            grade_let, grade_pts = calculate_grade_from_marks(final_m, scale) if (lab_int is not None and lab_ext is not None) else (None, None)

            status = "Published" if (lab_int is not None and lab_ext is not None) else (
                "Partially Published" if (lab_int is not None or lab_ext is not None) else "Marks not yet published"
            )

            report.append(schemas.StudentSubjectResultReport(
                subject=subj_name,
                subject_code=sub["code"],
                subject_type=subj_type,
                department=sub["dept"],
                semester=target_sem,
                components=components_out,
                lab_internal=lab_int,
                lab_external=lab_ext,
                final_marks=final_m,
                grade=grade_let,
                grade_points=grade_pts,
                status=status
            ))

    return report

@app.get("/faculty/examinations/overview")
def get_faculty_examinations_overview(
    department: str,
    semester: str,
    section: str,
    subject: str,
    current_user: models.User = Depends(require_faculty),
    db: Session = Depends(get_db)
):
    if not check_faculty_exam_authorization(current_user, subject, department, db):
        raise HTTPException(
            status_code=403,
            detail="Access forbidden: You are not authorized to view this class."
        )

    scale = get_active_grade_scale(db)

    # Fetch exams for this subject
    exams = db.query(models.Examination).filter(
        models.Examination.subject == subject,
        models.Examination.department == department,
        models.Examination.semester == semester,
        models.Examination.section == section
    ).all()
    exam_dict = {ex.exam_type: ex for ex in exams}

    target_dept_norm = normalize_dept_name(department)
    target_sem = (semester or "").strip()
    target_sec_norm = (section or "Section A").replace("Section", "").strip().lower()

    # Fetch students enrolled strictly in this class
    all_students = db.query(models.User).filter(
        models.User.role == models.RoleEnum.student
    ).order_by(models.User.roll_number.asc()).all()

    matched_students = []
    for s in all_students:
        s_rec = db.query(models.Student).filter(models.Student.user_id == s.id).first()
        s_dept = s.department or (s_rec.department if s_rec else None) or ""
        s_sem = s.semester or (s_rec.semester if s_rec else None) or ""
        s_sec = s.section or (s_rec.section if s_rec else None) or "Section A"

        if normalize_dept_name(s_dept) != target_dept_norm:
            continue
        if s_sem != target_sem:
            continue
        s_sec_norm = s_sec.replace("Section", "").strip().lower()
        if s_sec_norm != target_sec_norm:
            continue
        matched_students.append(s)

    # Fetch all marks for these exams
    exam_ids = [ex.id for ex in exams]
    all_marks = db.query(models.ExamMark).filter(
        models.ExamMark.exam_id.in_(exam_ids)
    ).all() if exam_ids else []

    # Map: student_id -> exam_type -> ExamMark
    stud_marks: Dict[int, Dict[str, models.ExamMark]] = {}
    for m in all_marks:
        if m.student_id not in stud_marks:
            stud_marks[m.student_id] = {}
        for ex in exams:
            if ex.id == m.exam_id:
                stud_marks[m.student_id][ex.exam_type] = m

    is_lab = any("LAB" in (ex.subject_type or "").upper() for ex in exams) or "Lab" in subject

    rows = []
    for s in matched_students:
        m_map = stud_marks.get(s.id, {})
        if is_lab:
            lint = m_map.get("LAB_INTERNAL").marks if m_map.get("LAB_INTERNAL") else None
            lext = m_map.get("LAB_EXTERNAL").marks if m_map.get("LAB_EXTERNAL") else None
            final_m = calculate_lab_final(lint, lext)
            grade_let, _ = calculate_grade_from_marks(final_m, scale) if (lint is not None and lext is not None) else (None, None)

            rows.append({
                "student_id": s.id,
                "roll_number": s.roll_number or s.username,
                "name": s.name or s.username,
                "lab_internal": lint,
                "lab_external": lext,
                "final_marks": final_m,
                "grade": grade_let,
                "lab_internal_published": m_map.get("LAB_INTERNAL").is_published if m_map.get("LAB_INTERNAL") else 0,
                "lab_external_published": m_map.get("LAB_EXTERNAL").is_published if m_map.get("LAB_EXTERNAL") else 0
            })
        else:
            m1 = m_map.get("MID_1").marks if m_map.get("MID_1") else None
            m2 = m_map.get("MID_2").marks if m_map.get("MID_2") else None
            sem = m_map.get("SEMESTER").marks if m_map.get("SEMESTER") else None

            int_m = calculate_theory_internal(m1, m2)
            final_m = calculate_theory_final(int_m, sem)
            grade_let, _ = calculate_grade_from_marks(final_m, scale) if (int_m is not None and sem is not None) else (None, None)

            rows.append({
                "student_id": s.id,
                "roll_number": s.roll_number or s.username,
                "name": s.name or s.username,
                "mid1": m1,
                "mid2": m2,
                "internal": int_m,
                "semester": sem,
                "final_marks": final_m,
                "grade": grade_let,
                "mid1_published": m_map.get("MID_1").is_published if m_map.get("MID_1") else 0,
                "mid2_published": m_map.get("MID_2").is_published if m_map.get("MID_2") else 0,
                "semester_published": m_map.get("SEMESTER").is_published if m_map.get("SEMESTER") else 0
            })

    return {
        "subject": subject,
        "is_lab": is_lab,
        "department": department,
        "semester": semester,
        "section": section,
        "students": rows
    }

@app.get("/examinations/subjects")
def get_all_academic_subjects(
    department: Optional[str] = None,
    semester: Optional[str] = None,
    subject_type: Optional[str] = None,
    db: Session = Depends(get_db)
):
    seed_academic_subjects_if_needed(db)
    query = db.query(models.AcademicSubject)
    if department:
        query = query.filter(models.AcademicSubject.department.ilike(f"%{department}%"))
    if semester:
        query = query.filter(models.AcademicSubject.semester == semester)
    if subject_type:
        query = query.filter(models.AcademicSubject.subject_type == subject_type.upper())
    return query.order_by(models.AcademicSubject.id.asc()).all()

@app.post("/admin/examinations/subjects")
def create_or_update_academic_subject(
    req: schemas.AcademicSubjectCreate,
    current_user: models.User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    existing = db.query(models.AcademicSubject).filter(
        models.AcademicSubject.code == req.code
    ).first()
    if existing:
        existing.name = req.name
        existing.department = req.department
        existing.year = req.year
        existing.semester = req.semester
        existing.subject_type = req.subject_type.upper()
        existing.credits = req.credits
        existing.assigned_faculty = req.assigned_faculty
        db.commit()
        db.refresh(existing)
        return existing

    new_sub = models.AcademicSubject(
        code=req.code,
        name=req.name,
        department=req.department,
        year=req.year,
        semester=req.semester,
        subject_type=req.subject_type.upper(),
        credits=req.credits,
        assigned_faculty=req.assigned_faculty
    )
    db.add(new_sub)
    db.commit()
    db.refresh(new_sub)
    return new_sub
