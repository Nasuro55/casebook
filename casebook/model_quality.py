"""Parse geometry and report coordinate, mesh and point-cloud consistency."""

import struct

import numpy as np


MAX_ITEMS = 2_000_000
MAX_TOPOLOGY_FACES = 200_000
SCALAR_TYPES = {
    'char': 'b', 'int8': 'b', 'uchar': 'B', 'uint8': 'B',
    'short': 'h', 'int16': 'h', 'ushort': 'H', 'uint16': 'H',
    'int': 'i', 'int32': 'i', 'uint': 'I', 'uint32': 'I',
    'float': 'f', 'float32': 'f', 'double': 'd', 'float64': 'd',
}
STL_TRIANGLES = np.dtype([('normal', '<f4', 3), ('vertices', '<f4', (3, 3)), ('attribute', '<u2')])


def count_check(count):
    if not 0 <= count <= MAX_ITEMS:
        raise ValueError('几何元素数超出本机解析上限')
    return count


def stl(path, binary):
    if binary:
        with path.open('rb') as stream:
            count = count_check(struct.unpack('<I', stream.read(84)[80:])[0])
            records = np.fromfile(stream, dtype=STL_TRIANGLES, count=count)
            if len(records) != count or stream.read(1):
                raise ValueError('STL 三角面片数与实际长度不符')
        return records['vertices'].reshape((-1, 3)), np.arange(3 * count).reshape((-1, 3)), True
    points = []
    in_facet = False
    with path.open(encoding='ascii') as stream:
        for line in stream:
            cols = line.split()
            if not cols:
                continue
            tag = cols[0].lower()
            if tag == 'facet':
                if in_facet:
                    raise ValueError('STL 面片块未闭合')
                in_facet, start = True, len(points)
            if tag == 'vertex':
                if not in_facet or len(cols) != 4:
                    raise ValueError('STL 顶点记录无效')
                points.append(tuple(map(float, cols[1:])))
                count_check(len(points))
            if tag == 'endfacet':
                if not in_facet or len(points) != start + 3:
                    raise ValueError('STL 面片应具有三个顶点')
                in_facet = False
    if in_facet:
        raise ValueError('STL 面片块未闭合')
    return points, np.arange(len(points)).reshape((-1, 3)), True


def obj(path):
    points, faces = [], []
    with path.open(encoding='utf-8-sig', errors='strict') as stream:
        for line in stream:
            cols = line.partition('#')[0].split()
            if not cols:
                continue
            if cols[0] == 'v':
                if len(cols) < 4:
                    raise ValueError('OBJ 顶点坐标不足三个')
                points.append(tuple(map(float, cols[1:4])))
                count_check(len(points))
            elif cols[0] == 'f':
                indices = [int(x.split('/')[0]) for x in cols[1:]]
                if 0 in indices:
                    raise ValueError('OBJ 顶点编号从 1 开始')
                triangle_fan(faces, [len(points) + i if i < 0 else i - 1 for i in indices])
    return points, faces, False


def triangle_fan(faces, indices):
    if len(indices) < 3 or any(index < 0 for index in indices):
        raise ValueError('网格面片的顶点索引无效')
    count_check(len(faces) + len(indices) - 2)
    faces.extend((indices[0], a, b) for a, b in zip(indices[1:], indices[2:]))


def header_lines(stream, end):
    for _ in range(1000):
        raw = stream.readline(16_385)
        if not raw or len(raw) > 16_384:
            break
        line = raw.decode('ascii').strip()
        if line:
            yield line.split()
        if line.startswith(end):
            return
    raise ValueError('几何文件头不完整')


def ply(path):
    points, faces = [], []
    with path.open('rb') as stream:
        elements = []
        encoding = None
        for cols in header_lines(stream, 'end_header'):
            if cols[0] == 'format':
                encoding = cols[1]
            elif cols[0] == 'element':
                elements.append((cols[1], count_check(int(cols[2])), []))
            elif cols[0] == 'property':
                if not elements or len(cols) not in (3, 5):
                    raise ValueError('PLY 元素属性出错')
                elements[-1][2].append(cols[1:])
        if encoding not in ('ascii', 'binary_little_endian', 'binary_big_endian'):
            raise ValueError('未知的 PLY 编码')
        count_check(sum(count for _, count, _ in elements))
        for name, count, properties in elements:
            if len(properties) > 128 or count and not properties:
                raise ValueError('PLY 属性定义无效')
            readers = []
            prefix = '<' if encoding == 'binary_little_endian' else '>'
            for prop in properties:
                if prop[0] == 'list':
                    readers.append((prop[-1], struct.Struct(prefix + SCALAR_TYPES[prop[1]]),
                                    struct.Struct(prefix + SCALAR_TYPES[prop[2]])))
                else:
                    readers.append((prop[-1], None, struct.Struct(prefix + SCALAR_TYPES[prop[0]])))
            for _ in range(count):
                ascii_values = iter(stream.readline(262_144).split()) if encoding == 'ascii' else None
                values = {}
                for key, length, reader in readers:
                    items = read_ply_value(stream, ascii_values, length) if length else 1
                    if not isinstance(items, int) or not 0 <= items <= 16_384:
                        raise ValueError('PLY 数组元素数量无效')
                    values[key] = ([read_ply_value(stream, ascii_values, reader) for _ in range(items)] if length
                                   else read_ply_value(stream, ascii_values, reader))
                if name == 'vertex':
                    points.append(tuple(values[axis] for axis in 'xyz'))
                if name == 'face':
                    indices = values.get('vertex_indices', values.get('vertex_index'))
                    if indices is None or not all(isinstance(i, int) for i in indices):
                        raise ValueError('PLY 缺少面片顶点编号')
                    triangle_fan(faces, indices)
    return points, faces, False


def read_ply_value(stream, tokens, reader):
    if tokens is None:
        return reader.unpack(stream.read(reader.size))[0]
    token = next(tokens)
    return float(token) if reader.format[-1] in 'fd' else int(token)


def lzf_data(source, size):
    output = bytearray()
    index = 0
    while index < len(source):
        ctrl = source[index]
        index += 1
        if ctrl < 32:
            length = ctrl + 1
            if index + length > len(source) or len(output) + length > size:
                raise ValueError('PCD 压缩字面量超出边界')
            output.extend(source[index:index + length])
            index += length
            continue
        length = ctrl >> 5
        distance = ((ctrl & 31) << 8) + 1
        if length == 7:
            length += source[index]
            index += 1
        distance += source[index]
        index += 1
        length += 2
        if distance > len(output) or len(output) + length > size:
            raise ValueError('PCD 压缩引用超出边界')
        previous = output[-distance:][:length]
        output.extend((previous * ((length + len(previous) - 1) // len(previous)))[:length])
    if len(output) != size:
        raise ValueError('PCD 解压长度与声明不符')
    return output


def pcd_compressed(stream, dtype, count):
    compressed, uncompressed = struct.unpack('<II', stream.read(8))
    if uncompressed != dtype.itemsize * count or max(compressed, uncompressed) > 128 * 1024**2:
        raise ValueError('PCD 压缩体积或解压体积超出声明')
    raw = stream.read(compressed)
    if len(raw) != compressed or stream.read(1):
        raise ValueError('PCD 压缩流长度与声明不符')
    data = lzf_data(raw, uncompressed)
    return np.column_stack([np.frombuffer(data, dtype.fields[axis][0], count,
                                          offset=dtype.fields[axis][1] * count) for axis in 'xyz'])


def pcd(path):
    with path.open('rb') as stream:
        header = {cols[0].upper(): cols[1:] for cols in header_lines(stream, 'DATA ')}
        encoding = header['DATA'][0]
        count = count_check(int(header['POINTS'][0]))
        width, height = int(header['WIDTH'][0]), int(header['HEIGHT'][0])
        if width < 1 or height < 1 or width * height != count:
            raise ValueError('PCD 的 WIDTH × HEIGHT 与 POINTS 不符')
        fields = header['FIELDS']
        sizes, kinds = list(map(int, header['SIZE'])), header['TYPE']
        counts = list(map(int, header.get('COUNT', ['1'] * len(fields))))
        if (len(fields) != len(set(fields)) or len(fields) != len(sizes) or len(kinds) != len(fields)
                or len(counts) != len(fields) or not 3 <= sum(counts) <= 256):
            raise ValueError('PCD 坐标列定义不完整')
        spec = []
        for name, kind, size, n in zip(fields, kinds, sizes, counts):
            if kind not in 'FIU' or size not in (1, 2, 4, 8) or kind == 'F' and size not in (4, 8) or n < 1:
                raise ValueError('PCD 坐标列类型无效')
            if name in ('x', 'y', 'z') and n != 1:
                raise ValueError('PCD 的 x、y、z 列应为单值')
            dtype = '<' + kind.lower() + str(size)
            spec.append((name, dtype, (n,)) if n > 1 else (name, dtype))
        dtype = np.dtype(spec)
        if encoding == 'binary_compressed':
            points = pcd_compressed(stream, dtype, count)
        elif encoding == 'binary':
            data = np.fromfile(stream, dtype, count=count)
            if len(data) != count or stream.read(1):
                raise ValueError('PCD 数据长度与声明不符')
            points = np.column_stack([data[axis] for axis in 'xyz'])
        elif encoding == 'ascii':
            offsets = np.cumsum([0, *counts[:-1]])
            axis_columns = [offsets[fields.index(axis)] for axis in 'xyz']
            points = np.empty((count, 3))
            for index in range(count):
                line = stream.readline(262_144).split()
                if len(line) != sum(counts):
                    raise ValueError('PCD 文本数据列数不正确')
                points[index] = [float(line[col]) for col in axis_columns]
            for line in stream:
                if line.strip():
                    raise ValueError('PCD 实际点数与声明不符')
        else:
            raise ValueError('未知的 PCD 编码')
    return {**coordinates(points), 'point_count': count, 'encoding': encoding}


def coordinates(points):
    if not len(points):
        raise ValueError('文件没有可用坐标')
    points = np.asarray(points, dtype=np.float64)
    valid = np.isfinite(points).all(axis=1)
    invalid = int((~valid).sum())
    subset = points[valid]
    return {'bounds': [subset.min(axis=0).tolist(), subset.max(axis=0).tolist()] if len(subset) else None,
            'invalid_vertices': invalid, 'issues': ['nonfinite_coordinates'] if invalid else []}


def mesh(points, faces, weld):
    points = np.asarray(points, dtype=np.float64)
    faces = np.asarray(faces, dtype=np.int64).reshape((-1, 3))
    report = coordinates(points)
    report.update(vertices=len(points), triangles=len(faces))
    if not len(faces):
        return report
    if faces.min() < 0 or faces.max() >= len(points):
        raise ValueError('网格引用了不存在的顶点')
    with np.errstate(invalid='ignore', over='ignore'):
        edge1, edge2 = points[faces[:, 1]] - points[faces[:, 0]], points[faces[:, 2]] - points[faces[:, 0]]
        zero_area = int((np.linalg.norm(np.cross(edge1, edge2), axis=1) <= 1e-12).sum())
    report['degenerate_triangles'] = zero_area
    if zero_area:
        report['issues'].append('degenerate_triangles')
    if len(faces) > MAX_TOPOLOGY_FACES or report['invalid_vertices']:
        report['issues'].append('topology_check_deferred')
        return report
    if weld:
        unique, vertices = np.unique(points, axis=0, return_inverse=True)
        faces = vertices[faces]
        report['unique_vertices'] = len(unique)
    edges = np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]])
    edges.sort(axis=1)
    _, incidence = np.unique(edges, axis=0, return_counts=True)
    boundary, nonmanifold = int((incidence == 1).sum()), int((incidence > 2).sum())
    report.update(boundary_edges=boundary, nonmanifold_edges=nonmanifold,
                  closed_by_edge_incidence=not (boundary or nonmanifold or zero_area))
    if nonmanifold:
        report['issues'].append('nonmanifold_edges')
    return report


def large_stl(path, count):
    lower, upper = np.full(3, np.inf), np.full(3, -np.inf)
    invalid = degenerate = 0
    with path.open('rb') as stream:
        stream.seek(84)
        for offset in range(0, count, 100_000):
            size = min(100_000, count - offset)
            rows = np.fromfile(stream, dtype=STL_TRIANGLES, count=size)
            if len(rows) != size:
                raise ValueError('STL 三角面片数与实际长度不符')
            triangles = np.asarray(rows['vertices'], dtype=np.float64)
            vertices = triangles.reshape((-1, 3))
            mask = np.isfinite(vertices).all(axis=1)
            invalid += int((~mask).sum())
            if mask.any():
                valid = vertices[mask]
                lower = np.minimum(lower, valid.min(axis=0))
                upper = np.maximum(upper, valid.max(axis=0))
            with np.errstate(invalid='ignore', over='ignore'):
                normal = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
                degenerate += int((np.linalg.norm(normal, axis=1) <= 1e-12).sum())
    issues = ['topology_check_deferred']
    if invalid:
        issues.append('nonfinite_coordinates')
    if degenerate:
        issues.append('degenerate_triangles')
    return {'triangles': count, 'vertices': count * 3, 'invalid_vertices': invalid,
            'degenerate_triangles': degenerate, 'bounds': [lower.tolist(), upper.tolist()] if
            np.isfinite(lower).all() else None, 'issues': issues}


def model_report(path, format_name):
    if format_name == 'stl_binary':
        filesize = path.stat().st_size
        with path.open('rb') as stream:
            count = struct.unpack('<I', stream.read(84)[80:])[0]
        if 84 + count * 50 != filesize:
            raise ValueError('STL 三角面片数与实际长度不符')
        if filesize > 1024**3:
            return {'triangles': count, 'issues': ['geometry_size_limit']}
        if count > MAX_TOPOLOGY_FACES:
            return large_stl(path, count)
    if path.stat().st_size > 128 * 1024**2:
        return {'issues': ['geometry_size_limit']}
    if format_name == 'pcd':
        return pcd(path)
    if format_name.startswith('stl'):
        result = stl(path, format_name == 'stl_binary')
    else:
        result = obj(path) if format_name == 'obj' else ply(path)
    return mesh(*result)
