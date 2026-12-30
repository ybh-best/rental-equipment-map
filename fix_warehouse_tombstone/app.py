from flask import Flask, render_template, request, send_file, jsonify, abort
import pandas as pd
import json
import os
from datetime import datetime
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, Border, Side, PatternFill
import sqlite3
import requests
import zipfile
import io
import re

# 导入配件平账蓝图
from parts_balance_bp import parts_balance_bp

app = Flask(__name__)
UPLOAD_FOLDER = 'uploads'
FILE_CACHE = {}
CACHE_TIMEOUT = 300
MAX_FILE_SIZE = 10 * 1024 * 1024

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# 限制上传文件大小（MAX_FILE_SIZE 在下面被真正启用，之前定义了但未生效）
app.config['MAX_CONTENT_LENGTH'] = MAX_FILE_SIZE
ALLOWED_EXTENSIONS = ('.xlsx', '.xls')


def is_allowed_excel(filename):
    """校验是否为允许的 Excel 文件（扩展名大小写不敏感）"""
    return os.path.splitext(str(filename))[1].lower() in ALLOWED_EXTENSIONS


def resolve_upload_file(filename):
    """
    把客户端传入的文件名安全解析为 uploads 目录内的路径。
    只接受纯文件名（保留中文），拒绝任何路径分隔符/路径穿越（../）。
    """
    if not filename:
        return None
    raw = str(filename)
    name = os.path.basename(raw.replace('\\', '/'))
    if not name or name != raw or name.startswith('.'):
        return None
    path = os.path.join(UPLOAD_FOLDER, name)
    upload_root = os.path.abspath(UPLOAD_FOLDER)
    if os.path.commonpath([os.path.abspath(path), upload_root]) != upload_root:
        return None
    return path


@app.errorhandler(413)
def file_too_large(error):
    return jsonify({
        'success': False,
        'message': f'文件过大，最大支持 {MAX_FILE_SIZE // 1024 // 1024}MB'
    }), 413


# JSON文件路径
WAREHOUSE_JSON = 'warehouse.json'
MODEL_HEIGHT_JSON = 'model_height.json'
# 仓库别名表：来源系统名称 -> 标准仓库名称（用户显式声明，如 {"汉阳仓（新）":"蔡甸仓"}）
WAREHOUSE_ALIAS_JSON = 'warehouse_aliases.json'
# 已删除仓库黑名单（墓碑）：删除过的仓库名列表。
# 作用：防止"上传Excel分析时按线索自动建仓"把用户已删除的仓库重新加回来。
# 手动重新添加同名仓库时自动解除拉黑。
DELETED_WAREHOUSE_JSON = 'deleted_warehouses.json'

def init_default_data():
    """初始化默认数据"""
    # 初始化仓库数据
    if not os.path.exists(WAREHOUSE_JSON):
        default_warehouses = [
            {"仓库名称": "汉阳仓"},
            {"仓库名称": "蔡甸仓"},
            {"仓库名称": "东西湖仓"},
            {"仓库名称": "江夏仓"},
            {"仓库名称": "天门仓"},
            {"仓库名称": "黄冈仓"},
            {"仓库名称": "黄石仓"},
            {"仓库名称": "咸宁仓"},
            {"仓库名称": "鄂州仓"},
            {"仓库名称": "荆州仓"},
            {"仓库名称": "襄阳仓"}
        ]
        with open(WAREHOUSE_JSON, 'w', encoding='utf-8') as f:
            json.dump(default_warehouses, f, ensure_ascii=False, indent=2)
    
    # 初始化型号高度数据
    if not os.path.exists(MODEL_HEIGHT_JSON):
        default_models = [
            {"型号": "剪叉平台10m", "高度": "10米"},
            {"型号": "剪叉平台12m", "高度": "12米"},
            {"型号": "剪叉平台8m", "高度": "8米"},
            {"型号": "剪叉平台6m", "高度": "6米"},
            {"型号": "电动直臂平台20m", "高度": "20米"},
            {"型号": "电动直臂平台26m", "高度": "26米"},
            {"型号": "电动曲臂平台16m", "高度": "16米"},
            {"型号": "电动曲臂平台20m", "高度": "20米"},
            {"型号": "柴油直臂平台30m", "高度": "30米"},
            {"型号": "柴油曲臂平台25m", "高度": "25米"}
        ]
        with open(MODEL_HEIGHT_JSON, 'w', encoding='utf-8') as f:
            json.dump(default_models, f, ensure_ascii=False, indent=2)

def load_warehouses():
    """加载仓库数据"""
    if os.path.exists(WAREHOUSE_JSON):
        with open(WAREHOUSE_JSON, 'r', encoding='utf-8') as f:
            return json.load(f)
    return []

def save_warehouses(data):
    """保存仓库数据"""
    with open(WAREHOUSE_JSON, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def load_warehouse_aliases():
    """加载仓库别名表，返回 {来源系统仓库名: 标准仓库名称}；文件缺失或损坏时返回空表"""
    if os.path.exists(WAREHOUSE_ALIAS_JSON):
        try:
            with open(WAREHOUSE_ALIAS_JSON, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return {str(k).strip(): str(v).strip() for k, v in data.items()
                    if str(k).strip() and str(v).strip()}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def load_deleted_warehouses():
    """加载已删除仓库黑名单（墓碑），返回去重的名称列表；文件缺失或损坏时返回空表"""
    if os.path.exists(DELETED_WAREHOUSE_JSON):
        try:
            with open(DELETED_WAREHOUSE_JSON, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, list):
                return sorted({str(x).strip() for x in data if str(x).strip()})
        except (json.JSONDecodeError, OSError):
            return {}
    return []


def save_deleted_warehouses(names):
    """保存已删除仓库黑名单（墓碑）"""
    with open(DELETED_WAREHOUSE_JSON, 'w', encoding='utf-8') as f:
        json.dump(sorted({str(x).strip() for x in names if str(x).strip()}),
                  f, ensure_ascii=False, indent=2)


def blacklist_warehouse(name):
    """把仓库名加入删除黑名单（幂等）"""
    name = str(name).strip()
    if not name:
        return
    names = load_deleted_warehouses()
    if name not in names:
        names.append(name)
        save_deleted_warehouses(names)


def unblacklist_warehouse(name):
    """把仓库名从删除黑名单移除（手动重新添加时调用，允许它回来）"""
    name = str(name).strip()
    if not name:
        return
    names = load_deleted_warehouses()
    if name in names:
        names.remove(name)
        save_deleted_warehouses(names)

def load_model_heights():
    """加载型号高度数据"""
    if os.path.exists(MODEL_HEIGHT_JSON):
        with open(MODEL_HEIGHT_JSON, 'r', encoding='utf-8') as f:
            return json.load(f)
    return []

def save_model_heights(data):
    """保存型号高度数据"""
    with open(MODEL_HEIGHT_JSON, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def clean_cell(value):
    """把 pandas 单元格转成干净字符串：nan/None/空白 -> ''"""
    if value is None:
        return ''
    text = str(value).strip()
    return '' if text.lower() in ('nan', 'none', 'nat') else text


def strip_warehouse_alias(name):
    """去掉仓库名里的括号注释，例如 汉阳仓（新）-> 汉阳仓、武汉仓(临时) -> 武汉仓"""
    return re.sub(r'[（(][^（）()]*[)）]', '', str(name)).strip()


def fuzzy_match_warehouse(keyword, warehouses, aliases=None):
    """匹配仓库：先查用户显式声明的别名表，再做双向包含的模糊匹配（去"仓"字、去括号）"""
    keyword = clean_cell(keyword)
    if not keyword:
        return None
    keyword_base = strip_warehouse_alias(keyword)
    valid_names = {wh["仓库名称"] for wh in warehouses}

    # 1) 显式别名优先（用户声明的归并关系，不做任何猜测）
    if aliases is None:
        aliases = load_warehouse_aliases()
    canonical = aliases.get(keyword) or aliases.get(keyword_base)
    if canonical in valid_names:
        return canonical

    # 2) 模糊匹配
    for wh in warehouses:
        wh_name = wh["仓库名称"]
        # 候选写法：原名 / 去括号 / 去"仓"字 / 去括号再去"仓"字
        candidates = {
            wh_name,
            strip_warehouse_alias(wh_name),
            wh_name.replace("仓", ""),
            strip_warehouse_alias(wh_name).replace("仓", ""),
        }
        for cand in candidates:
            if not cand:
                continue
            # 检查双向包含关系（原名与去括号名各比一次）
            if (cand in keyword or keyword in cand
                    or (keyword_base and (cand in keyword_base or keyword_base in cand))):
                return wh_name
    return None


# 在库设备可能携带仓库线索的列，按可信度依次回退：
# GPS 定位地址匹配不上时，继续查“存放仓库”，再查“位置”
WAREHOUSE_HINT_COLS = ('存放仓库', '位置')


def row_warehouse_hints(row, location_col):
    """提取一行设备的全部仓库线索：返回 (GPS定位, {列名: 干净值})"""
    gps = clean_cell(row.get(location_col, '')) if location_col else ''
    hints = {}
    for col in WAREHOUSE_HINT_COLS:
        if col in row.index:
            val = clean_cell(row.get(col, ''))
            if val:
                hints[col] = val
    return gps, hints


def match_row_warehouse(row, location_col, warehouses, aliases=None):
    """按 GPS定位 -> 存放仓库 -> 位置 的顺序匹配仓库，全部失败返回 None"""
    if aliases is None:
        aliases = load_warehouse_aliases()
    gps, hints = row_warehouse_hints(row, location_col)
    for candidate in (gps, *hints.values()):
        matched = fuzzy_match_warehouse(candidate, warehouses, aliases=aliases)
        if matched:
            return matched
    return None

def match_model_height(model, model_heights):
    """精确匹配型号高度"""
    model = str(model).strip()
    for mh in model_heights:
        if mh["型号"] == model:
            return mh["高度"]
    return None

def init_db():
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS todos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT,
            recurrence_type TEXT,
            recurrence_value INTEGER,
            next_remind_time TEXT,
            status TEXT,
            suspended_until TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    ''')
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS finance_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            amount REAL NOT NULL,
            category TEXT NOT NULL,
            description TEXT,
            created_at TEXT
        )
    ''')
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS finance_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            name TEXT NOT NULL,
            icon TEXT DEFAULT '📄',
            created_at TEXT
        )
    ''')
    
    cursor.execute('SELECT COUNT(*) FROM finance_categories')
    if cursor.fetchone()[0] == 0:
        default_categories = [
            ('income', '工资', '💼'),
            ('income', '奖金', '🎁'),
            ('income', '投资收益', '📈'),
            ('income', '其他收入', '💰'),
            ('expense', '餐饮', '🍜'),
            ('expense', '交通', '🚗'),
            ('expense', '购物', '🛒'),
            ('expense', '娱乐', '🎮'),
            ('expense', '水电费', '💧'),
            ('expense', '医疗', '🏥'),
            ('expense', '教育', '📚'),
            ('expense', '其他支出', '💸')
        ]
        cursor.executemany('INSERT INTO finance_categories (type, name, icon, created_at) VALUES (?, ?, ?, ?)',
                          [(cat[0], cat[1], cat[2], datetime.now().strftime('%Y-%m-%d %H:%M:%S')) for cat in default_categories])
    
    conn.commit()
    conn.close()

def beautify_excel(filepath):
    wb = load_workbook(filepath)
    ws = wb.active
    
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    
    header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF')
    
    for row in ws.iter_rows(min_row=1, max_row=1):
        for cell in row:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center')
    
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='center', vertical='center')
    
    for col in ws.columns:
        max_length = 0
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        adjusted_width = (max_length + 2) * 1.2
        ws.column_dimensions[col[0].column_letter].width = adjusted_width
    
    wb.save(filepath)

@app.route('/')
def home():
    return render_template('home.html')

@app.route('/equipment')
def equipment_page():
    warehouses = load_warehouses()
    model_heights = load_model_heights()
    return render_template('equipment_v2.html', 
                         warehouses=warehouses,
                         model_heights=model_heights)

# 仓库管理API
@app.route('/api/warehouses', methods=['GET'])
def get_warehouses_api():
    return jsonify(load_warehouses())

@app.route('/api/warehouses', methods=['POST'])
def add_warehouse_api():
    data = request.json
    name = data.get('仓库名称', '').strip()

    if not name:
        return jsonify({'success': False, 'message': '仓库名称不能为空'})

    warehouses = load_warehouses()
    if any(wh['仓库名称'] == name for wh in warehouses):
        return jsonify({'success': False, 'message': '仓库已存在'})

    warehouses.append({'仓库名称': name})
    save_warehouses(warehouses)
    # 手动重新添加 = 用户明确要这个仓库回来，从删除黑名单解除
    unblacklist_warehouse(name)
    return jsonify({'success': True, 'message': '仓库添加成功'})

@app.route('/api/warehouses/<int:index>', methods=['PUT'])
def update_warehouse_api(index):
    data = request.json
    new_name = data.get('仓库名称', '').strip()
    
    if not new_name:
        return jsonify({'success': False, 'message': '仓库名称不能为空'})
    
    warehouses = load_warehouses()
    if index < 0 or index >= len(warehouses):
        return jsonify({'success': False, 'message': '仓库不存在'})
    
    # 检查新名称是否与其他仓库冲突
    for i, wh in enumerate(warehouses):
        if i != index and wh['仓库名称'] == new_name:
            return jsonify({'success': False, 'message': '仓库名称已存在'})
    
    warehouses[index]['仓库名称'] = new_name
    save_warehouses(warehouses)
    return jsonify({'success': True, 'message': '仓库更新成功'})

@app.route('/api/warehouses/<int:index>', methods=['DELETE'])
def delete_warehouse_api(index):
    warehouses = load_warehouses()
    if index < 0 or index >= len(warehouses):
        return jsonify({'success': False, 'message': '仓库不存在'})

    removed_name = warehouses[index]['仓库名称']
    del warehouses[index]
    save_warehouses(warehouses)
    # 记入删除黑名单：之后的"自动建仓"不会再把它加回来；
    # 只有在"仓库管理"里手动重新添加同名仓库才会解除拉黑
    blacklist_warehouse(removed_name)
    return jsonify({'success': True,
                    'message': f'仓库「{removed_name}」已删除，且不会再被自动重建（手动重新添加可恢复）'})

# 型号高度管理API
@app.route('/api/model_heights', methods=['GET'])
def get_model_heights_api():
    return jsonify(load_model_heights())

@app.route('/api/model_heights', methods=['POST'])
def add_model_height_api():
    data = request.json
    model = data.get('型号', '').strip()
    height = data.get('高度', '').strip()
    
    if not model or not height:
        return jsonify({'success': False, 'message': '型号和高度不能为空'})
    
    model_heights = load_model_heights()
    if any(mh['型号'] == model for mh in model_heights):
        return jsonify({'success': False, 'message': '型号已存在'})
    
    model_heights.append({'型号': model, '高度': height})
    save_model_heights(model_heights)
    return jsonify({'success': True, 'message': '型号高度添加成功'})

@app.route('/api/model_heights/<int:index>', methods=['PUT'])
def update_model_height_api(index):
    data = request.json
    model = data.get('型号', '').strip()
    height = data.get('高度', '').strip()
    
    if not model or not height:
        return jsonify({'success': False, 'message': '型号和高度不能为空'})
    
    model_heights = load_model_heights()
    if index < 0 or index >= len(model_heights):
        return jsonify({'success': False, 'message': '型号不存在'})
    
    # 检查新型号是否与其他型号冲突
    for i, mh in enumerate(model_heights):
        if i != index and mh['型号'] == model:
            return jsonify({'success': False, 'message': '型号已存在'})
    
    model_heights[index]['型号'] = model
    model_heights[index]['高度'] = height
    save_model_heights(model_heights)
    return jsonify({'success': True, 'message': '型号高度更新成功'})

@app.route('/api/model_heights/<int:index>', methods=['DELETE'])
def delete_model_height_api(index):
    model_heights = load_model_heights()
    if index < 0 or index >= len(model_heights):
        return jsonify({'success': False, 'message': '型号不存在'})
    
    del model_heights[index]
    save_model_heights(model_heights)
    return jsonify({'success': True, 'message': '型号高度删除成功'})

# 上传高度映射文件
@app.route('/upload_height_mapping', methods=['POST'])
def upload_height_mapping():
    if 'file' not in request.files:
        return jsonify({'success': False, 'message': '未选择文件'})
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'message': '未选择文件'})
    
    if is_allowed_excel(file.filename):
        try:
            df = pd.read_excel(file)
            
            if '型号' not in df.columns or '高度' not in df.columns:
                return jsonify({'success': False, 'message': '文件格式不正确，需要包含"型号"和"高度"列'})
            
            model_heights = load_model_heights()
            added_count = 0
            updated_count = 0
            
            for _, row in df.iterrows():
                model = str(row['型号']).strip()
                height = str(row['高度']).strip()
                
                if not model or not height:
                    continue
                
                existing = next((mh for mh in model_heights if mh['型号'] == model), None)
                if existing:
                    existing['高度'] = height
                    updated_count += 1
                else:
                    model_heights.append({'型号': model, '高度': height})
                    added_count += 1
            
            save_model_heights(model_heights)
            return jsonify({
                'success': True,
                'message': f'成功导入 {added_count} 条新数据，更新 {updated_count} 条数据'
            })
        
        except Exception as e:
            return jsonify({'success': False, 'message': f'文件解析失败：{str(e)}'})
    
    return jsonify({'success': False, 'message': '只支持 xlsx/xls 格式'})

# 文件上传和分析
@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({'success': False, 'message': '未选择文件'})
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'message': '未选择文件'})
    
    if is_allowed_excel(file.filename):
        filepath = resolve_upload_file(file.filename)
        if not filepath:
            return jsonify({'success': False, 'message': '文件名不合法'})
        file.save(filepath)
        return jsonify({'success': True, 'filename': file.filename, 'filepath': file.filename})
    
    return jsonify({'success': False, 'message': '只支持 xlsx/xls 格式'})

@app.route('/analyze', methods=['POST'])
def analyze():
    data = request.json
    filename = data.get('filename') or data.get('filepath')
    
    try:
        filepath = resolve_upload_file(filename)
        if not filepath or not os.path.exists(filepath):
            return jsonify({'success': False, 'message': '文件不存在或已失效，请重新上传'})
        df = pd.read_excel(filepath)
        
        # 检查必需列 - 支持"最新定位"和"设备最新定位地址"两种列名
        location_col = '设备最新定位地址' if '设备最新定位地址' in df.columns else '最新定位'
        required_cols = ['占用单据', '存放仓库', '型号']
        missing_cols = [col for col in required_cols if col not in df.columns]
        if missing_cols:
            return jsonify({'success': False, 'message': f'缺少必需列：{", ".join(missing_cols)}'})
        
        warehouses = load_warehouses()
        model_heights = load_model_heights()
        aliases = load_warehouse_aliases()
        # 预检阶段同样应用删除黑名单口径，保证预检结果与最终生成一致
        deleted_whitelist = set(load_deleted_warehouses())

        unmatched_models = set()
        unmatched_warehouse_data = []

        for idx, row in df.iterrows():
            # 型号高度匹配对所有状态的设备都要做（包括进场中），
            # 否则只出现在进场中设备上的新型号永远不会被提示补录
            model = str(row['型号']).strip()
            if model and model.lower() != 'nan' and not match_model_height(model, model_heights):
                unmatched_models.add(model)

            occupy_document = str(row['占用单据']).strip()

            # 占用单据不为空则标记为进场中，跳过仓库匹配
            if occupy_document and occupy_document != 'nan' and occupy_document != 'None':
                continue

            # 匹配仓库：GPS 定位 -> 存放仓库 -> 位置，逐级回退（显式别名优先）
            location, hints = row_warehouse_hints(row, location_col)
            warehouse = match_row_warehouse(row, location_col, warehouses, aliases=aliases)
            # 若线索指向的仓名在删除黑名单里：它不会被自动建仓，视为"匹配不上"
            if not warehouse:
                clue_name = next((v for v in hints.values() if v), '')
                clue_name = aliases.get(clue_name) or aliases.get(
                    strip_warehouse_alias(clue_name)) or clue_name
                if clue_name and clue_name in deleted_whitelist:
                    warehouse = None

            if not warehouse:
                unmatched_warehouse_data.append({
                    'index': idx,
                    '定位': location,
                    '存放仓库': hints.get('存放仓库', ''),
                    '位置': hints.get('位置', '')
                })
        
        warehouse_names = [wh['仓库名称'] for wh in warehouses]
        
        return jsonify({
            'success': True,
            'has_unmatched': len(unmatched_models) > 0 or len(unmatched_warehouse_data) > 0,
            'unmatched_models': list(unmatched_models),
            'unmatched_warehouses': unmatched_warehouse_data,
            'available_warehouses': warehouse_names
        })
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'分析失败：{str(e)}'})

@app.route('/confirm_analysis', methods=['POST'])
def confirm_analysis():
    data = request.json or {}
    filename = data.get('filename') or data.get('filepath')
    model_mappings = data.get('model_mappings') or {}
    warehouse_mappings = data.get('warehouse_mappings') or {}

    try:
        filepath = resolve_upload_file(filename)
        if not filepath or not os.path.exists(filepath):
            return jsonify({'success': False, 'message': '文件不存在或已失效，请重新上传'})
        df = pd.read_excel(filepath)

        # 检查必需列 - 支持"最新定位"和"设备最新定位地址"两种列名
        location_col = '设备最新定位地址' if '设备最新定位地址' in df.columns else '最新定位'
        required_cols = ['占用单据', '存放仓库', '型号']
        missing_cols = [col for col in required_cols if col not in df.columns]
        if missing_cols:
            return jsonify({'success': False, 'message': f'缺少必需列：{", ".join(missing_cols)}'})

        warehouses = load_warehouses()
        model_heights = load_model_heights()

        # 处理新添加的型号高度
        for model, height in model_mappings.items():
            model = str(model).strip()
            height = str(height).strip()
            if not model or not height:
                continue
            existing = next((mh for mh in model_heights if mh['型号'] == model), None)
            if existing:
                existing['高度'] = height
            else:
                model_heights.append({'型号': model, '高度': height})
        if model_mappings:
            save_model_heights(model_heights)

        # 解析用户在未匹配弹窗中设置的“行级仓库覆盖”：
        #   key = 定位关键字|||行号          -> 选择了已有仓库
        #   key = 定位关键字|||行号|||new     -> 新建仓库
        # 旧代码只处理了 new，选择“已有仓库”的映射被直接丢弃，导致这些行仍被记为“未知”
        row_warehouse_override = {}
        new_warehouse_names = []
        for addr_info, warehouse_name in warehouse_mappings.items():
            parts = str(addr_info).split('|||')
            if len(parts) < 2:
                continue
            try:
                row_idx = int(parts[1])
            except (TypeError, ValueError):
                continue
            warehouse_name = str(warehouse_name).strip()
            if not warehouse_name:
                continue
            row_warehouse_override[row_idx] = warehouse_name
            if len(parts) >= 3 and parts[2] == 'new' and warehouse_name not in new_warehouse_names:
                new_warehouse_names.append(warehouse_name)

        # 保存新建仓库（用户在弹窗里明确选择"新建"的仓库，视为手动添加，解除拉黑）
        for warehouse_name in new_warehouse_names:
            if not any(wh['仓库名称'] == warehouse_name for wh in warehouses):
                warehouses.append({'仓库名称': warehouse_name})
                unblacklist_warehouse(warehouse_name)
        if new_warehouse_names:
            save_warehouses(warehouses)

        # 重新加载更新后的数据
        warehouses = load_warehouses()
        model_heights = load_model_heights()
        aliases = load_warehouse_aliases()
        # 删除黑名单：被用户删除过的仓库不再参与"自动建仓"，避免删除后下次分析复活
        deleted_whitelist = set(load_deleted_warehouses())
        warehouse_names = [wh['仓库名称'] for wh in warehouses]

        def find_height(model):
            """先精确匹配，失败后去掉括号/空格再匹配"""
            height = match_model_height(model, model_heights)
            if height:
                return height
            clean_model = model.replace('(', '').replace(')', '').replace('（', '').replace('）', '').strip()
            for mh in model_heights:
                clean_mh = mh['型号'].replace('(', '').replace(')', '').replace('（', '').replace('）', '').strip()
                if clean_mh == clean_model:
                    return mh['高度']
            return None

        # 分析数据 - 确定使用的列名
        df['归属仓库'] = ''
        df['设备状态'] = ''
        df['高度'] = ''

        # 按高度聚合的统计桶；只有成功匹配高度的设备才计入，保证报告行列合计一致
        height_buckets = {}
        unmatched_devices = []
        # 本次按线索自动新建的仓库（无需用户确认），循环结束后统一持久化
        auto_created_warehouses = []

        for idx, row in df.iterrows():
            occupy_document = clean_cell(row['占用单据'])
            is_in_progress = bool(occupy_document)

            model = clean_cell(row['型号'])
            height = find_height(model) if model else None
            if height:
                df.at[idx, '高度'] = height

            if is_in_progress:
                warehouse = '进场中'
                df.at[idx, '设备状态'] = '进场中'
                df.at[idx, '归属仓库'] = '进场中'
            else:
                # 优先使用用户为该行指定的仓库
                warehouse = row_warehouse_override.get(idx)
                if warehouse not in warehouse_names:
                    warehouse = None
                if not warehouse:
                    # GPS 定位没匹配上时，继续查存放仓库、位置（显式别名优先）
                    warehouse = match_row_warehouse(row, location_col, warehouses, aliases=aliases)
                if not warehouse:
                    # 仍匹配不上：直接按“存放仓库/位置”线索自动建仓归入，不再提示用户。
                    # 注意 GPS 原始地址不作为仓名，避免把一串地址建成仓库。
                    _, hints = row_warehouse_hints(row, location_col)
                    clue_name = next((v for v in hints.values() if v), '')
                    # 建仓前再过一次显式别名，防止别名指向的标准仓漏配
                    clue_name = aliases.get(clue_name) or aliases.get(
                        strip_warehouse_alias(clue_name)) or clue_name
                    # 用户已删除过的仓库不再自动重建（防止删除后下次分析"复活"）
                    if clue_name and clue_name in deleted_whitelist:
                        clue_name = ''
                    if clue_name:
                        warehouse = clue_name
                        if warehouse not in warehouse_names:
                            warehouse_names.append(warehouse)
                            warehouses.append({'仓库名称': warehouse})
                            auto_created_warehouses.append(warehouse)
                if warehouse:
                    df.at[idx, '归属仓库'] = warehouse
                    df.at[idx, '设备状态'] = '在库'
                else:
                    warehouse = '未知'
                    df.at[idx, '归属仓库'] = '未知'
                    df.at[idx, '设备状态'] = '未知'

            if height:
                bucket = height_buckets.setdefault(height, {'计数': 0})
                bucket['计数'] += 1
                bucket[warehouse] = bucket.get(warehouse, 0) + 1
            else:
                # 记录未匹配到高度的设备（未计入报告，前端需提示用户）
                unmatched_devices.append({
                    'index': idx,
                    '型号': model,
                    '占用单据': occupy_document,
                    '设备状态': df.at[idx, '设备状态'],
                    '归属仓库': df.at[idx, '归属仓库']
                })
        
        # 按线索自动新建的仓库持久化，下次上传即可直接匹配
        if auto_created_warehouses:
            save_warehouses(warehouses)

        # 生成统计报告
        def col_total(name):
            return sum(b.get(name, 0) for b in height_buckets.values())

        # 只展示实际有设备的仓库（按设备数量降序）
        sorted_warehouses = sorted(
            (wh for wh in warehouse_names if col_total(wh) > 0),
            key=col_total, reverse=True
        )
        # 未匹配到仓库的在库设备单独成列，保证每行“计数 = 各列之和”
        report_columns = list(sorted_warehouses)
        if col_total('未知') > 0:
            report_columns.append('未知')
        report_columns.append('进场中')

        # 创建报告DataFrame
        report_data = []

        # 添加标题行
        header_row = ['汉阳门店待租设备', '计数'] + report_columns
        report_data.append(header_row)

        # 添加数据行（0值显示为空）
        for height in sorted(height_buckets.keys()):
            bucket = height_buckets[height]
            row_data = [height, bucket['计数']]
            for wh in report_columns:
                val = bucket.get(wh, 0)
                row_data.append(val if val > 0 else '')
            report_data.append(row_data)

        # 添加汇总行：各列直接由数据行求和，保证账实相符
        matched_total = sum(b['计数'] for b in height_buckets.values())
        total_row = ['总数', matched_total]
        for wh in report_columns:
            val = col_total(wh)
            total_row.append(val if val > 0 else '')
        report_data.append(total_row)
        
        # 生成文件名：汉阳店设备库存+日期（格式：汉阳店设备库存5.26）
        today = datetime.now()
        output_filename = f'汉阳店设备库存{today.month}.{today.day}.xlsx'
        output_path = os.path.join(UPLOAD_FOLDER, output_filename)
        
        report_df = pd.DataFrame(report_data[1:], columns=report_data[0])
        report_df.to_excel(output_path, sheet_name='设备分析报告', index=False)
        
        beautify_excel(output_path)
        
        return jsonify({
            'success': True,
            'filename': output_filename,
            'output_file': output_filename,
            'matched_count': matched_total,
            'total_count': len(df),
            'unmatched_devices': unmatched_devices,
            'unmatched_count': len(unmatched_devices),
            'auto_created_warehouses': auto_created_warehouses
        })
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'生成报告失败：{str(e)}'})

@app.route('/download/<path:filename>')
def download_file(filename):
    filepath = resolve_upload_file(filename)
    if not filepath or not os.path.exists(filepath):
        abort(404)
    # download_name 让 Werkzeug 按 RFC 5987 编码中文文件名，避免浏览器乱码
    return send_file(filepath, as_attachment=True, download_name=os.path.basename(filepath))

@app.route('/view/<path:filename>')
def view_file(filename):
    """内联预览：iOS Safari 收到 inline 的 xlsx 会用内置 Quick Look 直接打开，无需先下载"""
    filepath = resolve_upload_file(filename)
    if not filepath or not os.path.exists(filepath):
        abort(404)
    return send_file(filepath, as_attachment=False, download_name=os.path.basename(filepath))

# 待办任务API（保持不变）
@app.route('/api/todos', methods=['GET'])
def api_get_todos():
    try:
        conn = sqlite3.connect('equipment.db')
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM todos ORDER BY next_remind_time ASC')
        columns = [desc[0] for desc in cursor.description]
        todos = cursor.fetchall()
        conn.close()
        
        result = []
        for row in todos:
            row_dict = {}
            for i, col in enumerate(columns):
                val = row[i]
                if val is None:
                    row_dict[col] = ''
                else:
                    row_dict[col] = str(val)
            result.append(row_dict)
        
        return jsonify(result)
    except Exception as e:
        print(f"获取待办任务失败：{e}")
        return jsonify([])

@app.route('/api/todos/pending', methods=['GET'])
def api_get_pending_todos():
    try:
        conn = sqlite3.connect('equipment.db')
        cursor = conn.cursor()
        cursor.execute('''
            SELECT * FROM todos 
            WHERE status = 'pending' 
            AND (suspended_until IS NULL OR suspended_until = '' OR suspended_until <= ?)
            ORDER BY next_remind_time ASC
        ''', (datetime.now().strftime('%Y-%m-%d %H:%M:%S'),))
        columns = [desc[0] for desc in cursor.description]
        todos = cursor.fetchall()
        conn.close()
        
        result = []
        for row in todos:
            row_dict = {}
            for i, col in enumerate(columns):
                val = row[i]
                if val is None:
                    row_dict[col] = ''
                else:
                    row_dict[col] = str(val)
            result.append(row_dict)
        
        return jsonify(result)
    except Exception as e:
        print(f"获取待处理任务失败：{e}")
        return jsonify([])

@app.route('/api/todos', methods=['POST'])
def api_add_todo():
    data = request.json
    if not data:
        return jsonify({'success': False, 'message': '请求数据为空'}), 400
    
    title = data.get('title')
    description = data.get('description', '')
    recurrence_type = data.get('recurrence_type', 'none')
    recurrence_value = data.get('recurrence_value', 1)
    next_remind_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    status = 'pending'
    suspended_until = ''
    created_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    updated_at = created_at
    
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO todos (title, description, recurrence_type, recurrence_value, next_remind_time, status, suspended_until, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (title, description, recurrence_type, recurrence_value, next_remind_time, status, suspended_until, created_at, updated_at))
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'message': '待办任务添加成功'})

@app.route('/api/todos/<int:todo_id>/complete', methods=['POST'])
def api_complete_todo(todo_id):
    try:
        conn = sqlite3.connect('equipment.db')
        cursor = conn.cursor()
        
        cursor.execute('DELETE FROM todos WHERE id = ?', (todo_id,))
        
        conn.commit()
        conn.close()
        return jsonify({'success': True, 'message': '待办任务已完成并删除'})
    except Exception as e:
        print(f"完成待办任务失败：{e}")
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/todos/<int:todo_id>/suspend', methods=['POST'])
def api_suspend_todo(todo_id):
    data = request.json
    hours = data.get('hours', 24)
    suspended_until = datetime.now() + datetime.timedelta(hours=hours)
    
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    cursor.execute('UPDATE todos SET suspended_until = ?, updated_at = ? WHERE id = ?',
                  (suspended_until.strftime('%Y-%m-%d %H:%M:%S'), datetime.now().strftime('%Y-%m-%d %H:%M:%S'), todo_id))
    conn.commit()
    conn.close()
    
    return jsonify({'success': True, 'message': f'待办任务已挂起 {hours} 小时'})

@app.route('/api/todos/<int:todo_id>', methods=['DELETE'])
def api_delete_todo(todo_id):
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    cursor.execute('DELETE FROM todos WHERE id = ?', (todo_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': '待办任务已删除'})

# 财务管理API（保持不变）
@app.route('/finance')
def finance_page():
    return render_template('finance.html')

@app.route('/api/finance/transactions', methods=['GET'])
def api_get_transactions():
    filter_type = request.args.get('filter', 'all')
    
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    if filter_type == 'all':
        cursor.execute('SELECT * FROM finance_transactions ORDER BY created_at DESC')
    else:
        cursor.execute('SELECT * FROM finance_transactions WHERE type = ? ORDER BY created_at DESC', (filter_type,))
    
    rows = cursor.fetchall()
    columns = [desc[0] for desc in cursor.description]
    transactions = []
    
    for row in rows:
        transaction = {}
        for i, col in enumerate(columns):
            transaction[col] = row[i]
        transactions.append(transaction)
    
    conn.close()
    return jsonify(transactions)

@app.route('/api/finance/transactions', methods=['POST'])
def api_add_transaction():
    data = request.get_json()
    
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('''
        INSERT INTO finance_transactions (type, amount, category, description, created_at)
        VALUES (?, ?, ?, ?, ?)
    ''', (data['type'], data['amount'], data['category'], data.get('description', ''), datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True})

@app.route('/api/finance/transactions/<int:id>', methods=['GET'])
def api_get_transaction(id):
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('SELECT * FROM finance_transactions WHERE id = ?', (id,))
    row = cursor.fetchone()
    
    if row:
        columns = [desc[0] for desc in cursor.description]
        transaction = {}
        for i, col in enumerate(columns):
            transaction[col] = row[i]
        conn.close()
        return jsonify(transaction)
    else:
        conn.close()
        return jsonify({'error': 'Transaction not found'}), 404

@app.route('/api/finance/transactions/<int:id>', methods=['PUT'])
def api_update_transaction(id):
    data = request.get_json()
    
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('''
        UPDATE finance_transactions 
        SET type = ?, amount = ?, category = ?, description = ?
        WHERE id = ?
    ''', (data['type'], data['amount'], data['category'], data.get('description', ''), id))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True})

@app.route('/api/finance/transactions/<int:id>', methods=['DELETE'])
def api_delete_transaction(id):
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('DELETE FROM finance_transactions WHERE id = ?', (id,))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True})

@app.route('/api/finance/stats')
def api_finance_stats():
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('SELECT SUM(amount) FROM finance_transactions WHERE type = "income"')
    total_income = cursor.fetchone()[0] or 0
    
    cursor.execute('SELECT SUM(amount) FROM finance_transactions WHERE type = "expense"')
    total_expense = cursor.fetchone()[0] or 0
    
    cursor.execute('SELECT COUNT(*) FROM finance_transactions')
    count = cursor.fetchone()[0] or 0
    
    conn.close()
    
    return jsonify({
        'total_income': total_income,
        'total_expense': total_expense,
        'balance': total_income - total_expense,
        'count': count
    })

@app.route('/api/finance/categories', methods=['GET'])
def api_get_categories():
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('SELECT * FROM finance_categories ORDER BY type, id')
    rows = cursor.fetchall()
    columns = [desc[0] for desc in cursor.description]
    categories = []
    
    for row in rows:
        cat = {}
        for i, col in enumerate(columns):
            cat[col] = row[i]
        categories.append(cat)
    
    conn.close()
    return jsonify(categories)

@app.route('/api/finance/categories', methods=['POST'])
def api_add_category():
    data = request.get_json()
    
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('INSERT INTO finance_categories (type, name, icon, created_at) VALUES (?, ?, ?, ?)',
                  (data['type'], data['name'], data.get('icon', '📄'), datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True})

@app.route('/api/finance/categories/<int:id>', methods=['DELETE'])
def api_delete_category(id):
    conn = sqlite3.connect('equipment.db')
    cursor = conn.cursor()
    
    cursor.execute('DELETE FROM finance_categories WHERE id = ?', (id,))
    
    conn.commit()
    conn.close()
    
    return jsonify({'success': True})

# 打印页面
@app.route('/print')
def print_page():
    return render_template('print.html')

from weekly_meeting_bp import weekly_meeting_bp

# 注册配件平账蓝图
app.register_blueprint(parts_balance_bp)
app.register_blueprint(weekly_meeting_bp, url_prefix='')

if __name__ == '__main__':
    init_default_data()
    init_db()
    app.run(host='0.0.0.0', port=5001, debug=False)
