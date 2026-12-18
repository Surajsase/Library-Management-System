import csv
import io
import posixpath
import re
import zipfile
from xml.etree import ElementTree


MAIN_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PKG_REL_NS = 'http://schemas.openxmlformats.org/package/2006/relationships'
NAMESPACES = {'main': MAIN_NS, 'rel': REL_NS, 'pkg': PKG_REL_NS}


def _column_index(cell_reference):
    letters = re.match(r'[A-Z]+', cell_reference)
    if not letters:
        raise ValueError(f'Invalid spreadsheet cell reference: {cell_reference}')
    result = 0
    for letter in letters.group():
        result = result * 26 + ord(letter) - ord('A') + 1
    return result - 1


def _shared_strings(archive):
    if 'xl/sharedStrings.xml' not in archive.namelist():
        return []
    root = ElementTree.fromstring(archive.read('xl/sharedStrings.xml'))
    return [
        ''.join(text.text or '' for text in item.findall('.//main:t', NAMESPACES))
        for item in root.findall('main:si', NAMESPACES)
    ]


def _cell_value(cell, shared_strings):
    cell_type = cell.get('t')
    if cell_type == 'inlineStr':
        return ''.join(
            text.text or ''
            for text in cell.findall('.//main:t', NAMESPACES)
        )
    value = cell.find('main:v', NAMESPACES)
    if value is None or value.text is None:
        return ''
    if cell_type == 's':
        try:
            return shared_strings[int(value.text)]
        except (ValueError, IndexError) as exc:
            raise ValueError('Workbook contains an invalid shared string reference.') from exc
    return value.text


def read_xlsx_records(uploaded_file, sheet_name=None):
    try:
        archive = zipfile.ZipFile(uploaded_file)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError('The uploaded file is not a valid .xlsx workbook.') from exc

    with archive:
        if len(archive.infolist()) > 1000 or sum(
            item.file_size for item in archive.infolist()
        ) > 20 * 1024 * 1024:
            raise ValueError('The Excel workbook contains too much uncompressed data.')
        try:
            workbook = ElementTree.fromstring(archive.read('xl/workbook.xml'))
            relationships = ElementTree.fromstring(
                archive.read('xl/_rels/workbook.xml.rels')
            )
        except (KeyError, ElementTree.ParseError) as exc:
            raise ValueError('The file is not a valid .xlsx workbook.') from exc

        relationship_targets = {
            relation.get('Id'): relation.get('Target')
            for relation in relationships.findall('pkg:Relationship', NAMESPACES)
        }
        sheets = workbook.findall('main:sheets/main:sheet', NAMESPACES)
        sheet = next(
            (
                item for item in sheets
                if sheet_name is None or item.get('name') == sheet_name
            ),
            None,
        )
        if sheet is None:
            if sheet_name:
                raise ValueError(f'Workbook must contain a "{sheet_name}" worksheet.')
            raise ValueError('The Excel workbook has no worksheet.')

        target = relationship_targets.get(sheet.get(f'{{{REL_NS}}}id'))
        if not target:
            raise ValueError('Could not locate the selected worksheet.')
        worksheet_path = posixpath.normpath(
            target.lstrip('/') if target.startswith('/') else posixpath.join('xl', target)
        )
        try:
            worksheet = ElementTree.fromstring(archive.read(worksheet_path))
            shared_strings = _shared_strings(archive)
        except (KeyError, ElementTree.ParseError) as exc:
            raise ValueError('Could not read the Excel worksheet.') from exc

        rows = []
        for row in worksheet.findall('.//main:sheetData/main:row', NAMESPACES):
            cells = {}
            for cell in row.findall('main:c', NAMESPACES):
                cells[_column_index(cell.get('r', ''))] = _cell_value(
                    cell, shared_strings
                )
            rows.append(cells)

    if not rows:
        raise ValueError('The worksheet is empty.')
    headers = {
        index: value.strip()
        for index, value in rows[0].items()
        if value.strip()
    }
    return [
        {
            header: row.get(index, '').strip()
            for index, header in headers.items()
        }
        for row in rows[1:]
        if any(value.strip() for value in row.values())
    ]


def read_csv_records(uploaded_file):
    try:
        text = uploaded_file.read().decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValueError('CSV files must use UTF-8 encoding.') from exc
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError('The CSV file must include a header row.')
    return [
        {
            (header or '').strip(): (value or '').strip()
            for header, value in row.items()
        }
        for row in reader
        if any((value or '').strip() for value in row.values())
    ]


def read_spreadsheet_records(uploaded_file):
    extension = uploaded_file.name.rsplit('.', 1)[-1].lower()
    uploaded_file.seek(0)
    if extension == 'csv':
        records = read_csv_records(uploaded_file)
    elif extension == 'xlsx':
        records = read_xlsx_records(uploaded_file)
    else:
        raise ValueError('Upload a .csv or .xlsx file.')
    uploaded_file.seek(0)
    return records
