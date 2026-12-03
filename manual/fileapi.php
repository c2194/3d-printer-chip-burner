<?php
/**
 * ============================================================================
 *  手册文件管理 API（单文件）
 * ============================================================================
 * 部署：把本文件放到要管理的目录（例如服务器上的 manual/ 根，与 index.html 同级）。
 *       脚本只能读写「自己所在目录及其子目录」，任何向上越界（..、符号链接）一律拒绝。
 *
 * 鉴权：所有请求都必须携带固定密码：
 *       ① HTTP 头  X-Auth-Password: <密码>          ← 推荐（不会写进访问日志）
 *       ② HTTP Basic 认证（用户名随意，密码填口令）
 *       ③ 参数 pw=<密码>（GET/POST 均可；注意 URL 会进服务器访问日志）
 *       密码优先取同目录下的 .fileapi_pw 文件内容（一行），没有该文件则用下方 API_PASSWORD。
 *       —— 这样可以把真实口令放在服务器上、不写进代码/仓库。
 *
 * 接口（一律返回 JSON；失败：{"ok":false,"err":"..."}）：
 *   GET  ?act=help                                接口说明
 *   GET  ?act=info                                根目录、PHP 版本、上传限制、磁盘剩余
 *   GET  ?act=list[&dir=子目录]                    列出目录（目录在前，自然排序）
 *   POST ?act=upload  multipart file=@文件 [&dir=子目录] [&overwrite=1]
 *        多文件：-F "file=@a.png" -F "file=@b.png" 或 -F "file[]=@a" -F "file[]=@b"
 *        重名默认自动改名（name-1.png）；overwrite=1 则覆盖
 *   POST ?act=mkdir   path=新目录（可多级，递归创建）
 *   POST ?act=delete  path=文件或目录 [&recursive=1]
 *        删文件；目录必须为空，recursive=1 时递归删除
 *
 * PowerShell / curl 示例：
 *   curl.exe -H "X-Auth-Password: 口令" "https://站点/manual/fileapi.php?act=list"
 *   curl.exe -H "X-Auth-Password: 口令" -F "file=@.\index.html" "https://站点/manual/fileapi.php?act=upload"
 *   curl.exe -H "X-Auth-Password: 口令" -F "file=@.\a.png" -F "dir=assets" "https://站点/manual/fileapi.php?act=upload"
 *   curl.exe -H "X-Auth-Password: 口令" -d "path=assets/new" "https://站点/manual/fileapi.php?act=mkdir"
 *   curl.exe -H "X-Auth-Password: 口令" -d "path=assets/old.png" "https://站点/manual/fileapi.php?act=delete"
 *
 * 限制：
 *   · 上传大小同时受 MAX_UPLOAD_BYTES 与 php.ini（upload_max_filesize / post_max_size）约束
 *   · 默认禁止上传 .php/.phtml/.phar/.htaccess 等服务器可执行或配置类文件
 *   · 不能删除本脚本自身与 .fileapi_pw
 * ============================================================================
 */

declare(strict_types=1);

/* --------------------------------- 配置 --------------------------------- */
define('API_PASSWORD', 'CHANGE_ME');   // ★ 固定密码：部署前务必改成自己的
define('MAX_UPLOAD_BYTES', 64 * 1024 * 1024);   // 单文件上限 64MB（还受 php.ini 限制）
define('API_ROOT', __DIR__);                    // 管理范围 = 本文件所在目录
define('PW_FILE', __DIR__ . '/.fileapi_pw');    // 可选：一行口令，存在则覆盖 API_PASSWORD

// 默认禁止上传的扩展名（服务器可执行/配置文件）
const FORBIDDEN_EXT = [
    'php', 'php3', 'php4', 'php5', 'php7', 'php8', 'pht', 'phtml', 'phar',
    'cgi', 'pl', 'py', 'rb', 'sh', 'bash',
    'asp', 'aspx', 'jsp', 'jspx', 'shtml', 'htaccess', 'htpasswd',
];
/* ------------------------------------------------------------------------ */

ini_set('display_errors', '0');
error_reporting(E_ALL);

/* -------------------------------- 基础工具 -------------------------------- */

function respond(array $data, int $code = 200): void
{
    http_response_code($code);
    if (!headers_sent()) {
        header('Content-Type: application/json; charset=utf-8');
        header('Cache-Control: no-store');
        header('X-Content-Type-Options: nosniff');
        header('X-Robots-Tag: noindex, nofollow');
    }
    echo json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_PRETTY_PRINT);
    exit;
}

function fail(string $msg, int $code = 400): void
{
    respond(['ok' => false, 'err' => $msg], $code);
}

/** 读取 GET 或 POST 参数（同名时 GET 优先） */
function param(string $name, string $default = ''): string
{
    if (isset($_GET[$name]) && is_string($_GET[$name])) {
        return $_GET[$name];
    }
    if (isset($_POST[$name]) && is_string($_POST[$name])) {
        return $_POST[$name];
    }
    return $default;
}

/** 布尔开关：1/true/yes/on */
function flag(string $name): bool
{
    return in_array(strtolower(trim(param($name))), ['1', 'true', 'yes', 'on'], true);
}

/** 从各种来源取客户端口令 */
function givenPassword(): string
{
    $h = $_SERVER['HTTP_X_AUTH_PASSWORD'] ?? '';
    if (is_string($h) && $h !== '') {
        return $h;
    }
    if (isset($_SERVER['PHP_AUTH_PW']) && is_string($_SERVER['PHP_AUTH_PW']) && $_SERVER['PHP_AUTH_PW'] !== '') {
        return $_SERVER['PHP_AUTH_PW'];
    }
    $auth = $_SERVER['HTTP_AUTHORIZATION'] ?? ($_SERVER['REDIRECT_HTTP_AUTHORIZATION'] ?? '');
    if (is_string($auth) && stripos($auth, 'basic ') === 0) {
        $raw = base64_decode(substr($auth, 6), true);
        if ($raw !== false && strpos($raw, ':') !== false) {
            return explode(':', $raw, 2)[1];
        }
    }
    $pw = param('pw');
    return $pw !== '' ? $pw : param('password');
}

function uploadErrText(int $code): string
{
    switch ($code) {
        case UPLOAD_ERR_INI_SIZE:   return '超过 php.ini 的 upload_max_filesize';
        case UPLOAD_ERR_FORM_SIZE:  return '超过表单 MAX_FILE_SIZE';
        case UPLOAD_ERR_PARTIAL:    return '文件只上传了一部分';
        case UPLOAD_ERR_NO_FILE:    return '没有文件';
        case UPLOAD_ERR_NO_TMP_DIR: return '服务器缺少临时目录';
        case UPLOAD_ERR_CANT_WRITE: return '写临时文件失败';
        case UPLOAD_ERR_EXTENSION:  return '被 PHP 扩展中断';
        default:                    return '上传错误码 ' . $code;
    }
}

/* -------------------------------- 路径安全 -------------------------------- */

/** 规范化客户端给的相对路径：折叠空段与 .，拒绝空字节与 .. */
function normalizeRel(string $rel): string
{
    $rel = str_replace('\\', '/', trim($rel));
    if (strpos($rel, "\0") !== false) {
        fail('非法路径');
    }
    $parts = [];
    foreach (explode('/', $rel) as $seg) {
        if ($seg === '' || $seg === '.') {
            continue;
        }
        if ($seg === '..') {
            fail('非法路径：不允许 ..');
        }
        $parts[] = $seg;
    }
    return implode('/', $parts);
}

/** $path 是否在 $base 之内（均应为 realpath 结果） */
function isInside(string $base, string $path): bool
{
    $base = rtrim($base, '/\\');
    return $path === $base
        || strpos($path . DIRECTORY_SEPARATOR, $base . DIRECTORY_SEPARATOR) === 0;
}

/**
 * 相对路径 → 绝对路径
 * $mustExist = true：目标必须存在（返回 realpath）
 * $mustExist = false：目标可以尚不存在（用于 mkdir），但最近的已存在祖先必须仍在根目录内
 */
function resolvePath(string $rel, bool $mustExist): string
{
    $base = realpath(API_ROOT);
    if ($base === false) {
        fail('根目录不可用', 500);
    }
    $rel = normalizeRel($rel);
    if ($rel === '') {
        if ($mustExist) {
            return $base;
        }
        fail('路径不能为空');
    }

    $path = API_ROOT . '/' . $rel;

    if ($mustExist) {
        $real = realpath($path);
        if ($real === false) {
            fail('路径不存在：' . $rel, 404);
        }
        if (!isInside($base, $real)) {
            fail('路径越界', 403);
        }
        return $real;
    }

    $probe = $path;
    while (!file_exists($probe) && !is_link($probe)) {
        $parent = dirname($probe);
        if ($parent === $probe) {
            fail('非法路径');
        }
        $probe = $parent;
    }
    $real = realpath($probe);
    if ($real === false) {
        fail('路径不可用：' . $rel, 400);
    }
    if (!isInside($base, $real)) {
        fail('路径越界', 403);
    }
    if ($probe !== $path && !is_dir($probe)) {
        fail('路径中已有同名文件：' . $rel, 409);
    }
    return $path;
}

/** 上传文件名净化：去路径、去控制字符、替换非法字符、去首尾点/空格 */
function sanitizeName(string $name): string
{
    $name = str_replace('\\', '/', $name);
    $name = basename($name);
    $t = preg_replace('/[\x00-\x1F\x7F]/u', '', $name);
    if ($t !== null) {
        $name = $t;
    }
    $t = preg_replace('/[\/\\\\:*?"<>|]/u', '_', $name);
    if ($t !== null) {
        $name = $t;
    }
    $name = trim($name);
    $name = rtrim($name, ". \t");
    $name = ltrim($name, ". \t");
    if ($name === '') {
        $name = 'upload_' . date('Ymd_His');
    }
    return $name;
}

function isForbiddenName(string $name): bool
{
    $ext = strtolower((string)pathinfo($name, PATHINFO_EXTENSION));
    return in_array($ext, FORBIDDEN_EXT, true);
}

/** 重名时自动加 -1/-2… 后缀 */
function uniqueTarget(string $dirAbs, string $name): string
{
    $target = $dirAbs . '/' . $name;
    if (!file_exists($target)) {
        return $target;
    }
    $ext  = (string)pathinfo($name, PATHINFO_EXTENSION);
    $stem = $ext === '' ? $name : substr($name, 0, -strlen($ext) - 1);
    for ($i = 1; $i < 1000; $i++) {
        $try = $stem . '-' . $i . ($ext === '' ? '' : '.' . $ext);
        if (!file_exists($dirAbs . '/' . $try)) {
            return $dirAbs . '/' . $try;
        }
    }
    fail('同名文件过多：' . $name, 409);
}

/** 把 $_FILES['file']（单文件或 file[] 数组）统一成列表 */
function normalizeUploads(array $f): array
{
    $out = [];
    if (isset($f['name']) && is_array($f['name'])) {
        foreach ($f['name'] as $i => $n) {
            $out[] = [
                'name' => (string)$n,
                'tmp'  => (string)($f['tmp_name'][$i] ?? ''),
                'err'  => (int)($f['error'][$i] ?? UPLOAD_ERR_NO_FILE),
                'size' => (int)($f['size'][$i] ?? 0),
            ];
        }
    } elseif (isset($f['name'])) {
        $out[] = [
            'name' => (string)$f['name'],
            'tmp'  => (string)($f['tmp_name'] ?? ''),
            'err'  => (int)($f['error'] ?? UPLOAD_ERR_NO_FILE),
            'size' => (int)($f['size'] ?? 0),
        ];
    }
    return $out;
}

/** 递归删除（跳过本脚本自身） */
function rrmdir(string $dir): bool
{
    $self = realpath(__FILE__);
    $list = @scandir($dir);
    if ($list === false) {
        return false;
    }
    foreach ($list as $n) {
        if ($n === '.' || $n === '..') {
            continue;
        }
        $p = $dir . '/' . $n;
        if (realpath($p) === $self) {
            continue;                       // 保留本脚本
        }
        if (is_dir($p) && !is_link($p)) {
            if (!rrmdir($p)) {
                return false;
            }
        } elseif (!@unlink($p)) {
            return false;
        }
    }
    return @rmdir($dir);
}

/* -------------------------------- 各操作 --------------------------------- */

function actionList(): void
{
    $dir = param('dir');
    $abs = resolvePath($dir, true);
    if (!is_dir($abs)) {
        fail('不是目录：' . ($dir === '' ? '/' : $dir), 400);
    }

    $items = [];
    foreach (scandir($abs) ?: [] as $n) {
        if ($n === '.' || $n === '..') {
            continue;
        }
        $p    = $abs . '/' . $n;
        $isDir = is_dir($p);
        $m     = @filemtime($p);
        $items[] = [
            'name'  => $n,
            'type'  => $isDir ? 'dir' : 'file',
            'size'  => $isDir ? null : (int)@filesize($p),
            'mtime' => $m === false ? null : date('Y-m-d H:i:s', $m),
        ];
    }
    usort($items, static function (array $a, array $b): int {
        if ($a['type'] !== $b['type']) {
            return $a['type'] === 'dir' ? -1 : 1;
        }
        return strnatcasecmp($a['name'], $b['name']);
    });

    $rel = normalizeRel($dir);
    respond([
        'ok'       => true,
        'dir'      => $rel === '' ? '/' : $rel . '/',
        'canWrite' => is_writable($abs),
        'count'    => count($items),
        'entries'  => $items,
    ]);
}

function actionUpload(): void
{
    if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
        fail('upload 必须使用 POST（multipart/form-data）', 405);
    }
    // 请求体超过 post_max_size 时，PHP 会把 $_POST / $_FILES 一起清空
    if (empty($_POST) && empty($_FILES)) {
        fail('请求体为空或被 PHP 截断（检查 php.ini 的 post_max_size，当前为 '
            . (string)ini_get('post_max_size') . '）', 413);
    }

    $dir    = param('dir');
    $dirAbs = resolvePath($dir, true);
    if (!is_dir($dirAbs)) {
        fail('dir 不是目录：' . ($dir === '' ? '/' : $dir), 400);
    }
    if (!is_writable($dirAbs)) {
        fail('目录不可写：' . ($dir === '' ? '/' : $dir), 500);
    }
    if (!isset($_FILES['file'])) {
        fail('缺少文件字段 file（表单名必须是 file 或 file[]）', 400);
    }

    $overwrite = flag('overwrite');
    $relDir    = normalizeRel($dir);
    $relDir    = $relDir === '' ? '' : $relDir . '/';
    $uploaded  = [];
    $failed    = [];

    foreach (normalizeUploads($_FILES['file']) as $f) {
        $orig = $f['name'];

        if ($f['err'] !== UPLOAD_ERR_OK) {
            $failed[] = ['name' => $orig, 'err' => uploadErrText($f['err'])];
            continue;
        }
        if ($f['tmp'] === '' || !is_uploaded_file($f['tmp'])) {
            $failed[] = ['name' => $orig, 'err' => '不是有效的上传文件'];
            continue;
        }
        if ($f['size'] <= 0) {
            $failed[] = ['name' => $orig, 'err' => '空文件'];
            continue;
        }
        if ($f['size'] > MAX_UPLOAD_BYTES) {
            $failed[] = ['name' => $orig, 'err' => '超过上限 ' . MAX_UPLOAD_BYTES . ' 字节'];
            continue;
        }

        $name = sanitizeName($orig);
        if (isForbiddenName($name)) {
            $failed[] = ['name' => $orig, 'err' => '禁止上传该类型（服务器可执行/配置类）'];
            continue;
        }

        $target  = $overwrite ? $dirAbs . '/' . $name : uniqueTarget($dirAbs, $name);
        if (is_dir($target)) {
            $failed[] = ['name' => $orig, 'err' => '目标是目录，无法覆盖'];
            continue;
        }
        $existed = is_file($target);
        if ($overwrite && $existed && !@unlink($target)) {
            $failed[] = ['name' => $orig, 'err' => '无法覆盖同名文件（权限？）'];
            continue;
        }
        if (!@move_uploaded_file($f['tmp'], $target)) {
            $failed[] = ['name' => $orig, 'err' => '保存失败（目录权限？磁盘满？）'];
            continue;
        }

        $stored     = basename($target);
        $uploaded[] = [
            'name'        => $stored,
            'from'        => $orig,
            'path'        => $relDir . $stored,
            'size'        => (int)@filesize($target),
            'overwritten' => $overwrite && $existed,
        ];
    }

    $ok = count($failed) === 0 && count($uploaded) > 0;
    respond([
        'ok'       => $ok,
        'dir'      => $relDir === '' ? '/' : $relDir,
        'uploaded' => $uploaded,
        'failed'   => $failed,
    ], count($uploaded) > 0 ? 200 : 400);
}

function actionMkdir(): void
{
    $path = param('path');
    if ($path === '') {
        fail('缺少 path（要创建的目录，如 assets/new）');
    }
    $abs = resolvePath($path, false);
    if (file_exists($abs)) {
        fail('已存在：' . normalizeRel($path), 409);
    }
    if (!@mkdir($abs, 0755, true)) {
        fail('创建失败（权限？）', 500);
    }
    respond(['ok' => true, 'created' => normalizeRel($path) . '/']);
}

function actionDelete(): void
{
    $path = param('path');
    if ($path === '') {
        fail('缺少 path（要删除的文件或目录）');
    }
    $rel = normalizeRel($path);
    if ($rel === '') {
        fail('不能删除根目录', 403);
    }
    if ($rel === '.fileapi_pw') {
        fail('不能删除密码配置文件', 403);
    }

    resolvePath($rel, true);            // 校验：目标存在且在根目录之内（越界会直接报错）
    $abs = API_ROOT . '/' . $rel;       // 用原始路径操作：删符号链接时只删链接本身
    if (realpath($abs) === realpath(__FILE__)) {
        fail('不能删除本脚本自身', 403);
    }

    if (is_dir($abs) && !is_link($abs)) {
        if (flag('recursive')) {
            if (!rrmdir($abs)) {
                fail('递归删除失败（权限？）', 500);
            }
            respond(['ok' => true, 'deleted' => $rel . '/', 'type' => 'dir', 'recursive' => true]);
        }
        $left = array_diff(scandir($abs) ?: [], ['.', '..']);
        if (count($left) > 0) {
            fail('目录不为空（要连同内容删除请加 recursive=1）', 409);
        }
        if (!@rmdir($abs)) {
            fail('删除空目录失败（权限？）', 500);
        }
        respond(['ok' => true, 'deleted' => $rel . '/', 'type' => 'dir']);
    }

    if (!@unlink($abs)) {
        fail('删除失败（权限？）', 500);
    }
    respond(['ok' => true, 'deleted' => $rel, 'type' => 'file']);
}

function actionInfo(): void
{
    $free = @disk_free_space(API_ROOT);
    respond([
        'ok'       => true,
        'root'     => API_ROOT,
        'php'      => PHP_VERSION,
        'os'       => PHP_OS_FAMILY,
        'writable' => is_writable(API_ROOT),
        'disk_free' => $free === false ? null : (float)$free,
        'limits'   => [
            'max_upload_bytes'    => MAX_UPLOAD_BYTES,
            'upload_max_filesize' => (string)ini_get('upload_max_filesize'),
            'post_max_size'       => (string)ini_get('post_max_size'),
            'max_file_uploads'    => (string)ini_get('max_file_uploads'),
            'memory_limit'        => (string)ini_get('memory_limit'),
        ],
    ]);
}

function actionHelp(): void
{
    respond([
        'ok'      => true,
        'name'    => '手册文件管理 API',
        'auth'    => ['X-Auth-Password: <口令>（推荐）', 'HTTP Basic 认证的口令部分', '参数 pw=<口令>'],
        'actions' => [
            'info'   => 'GET  ?act=info',
            'list'   => 'GET  ?act=list[&dir=子目录]',
            'upload' => 'POST ?act=upload  multipart: file=@文件 [&dir=子目录] [&overwrite=1]',
            'mkdir'  => 'POST ?act=mkdir   path=新目录（可多级）',
            'delete' => 'POST ?act=delete  path=文件或目录 [&recursive=1]',
            'help'   => 'GET  ?act=help',
        ],
        'note'    => '所有操作限于本脚本所在目录及其子目录；上传大小受 MAX_UPLOAD_BYTES 与 php.ini 共同限制。',
    ]);
}

/* -------------------------------- 运行时 -------------------------------- */

set_exception_handler(static function (Throwable $e): void {
    respond(['ok' => false, 'err' => 'server error: ' . $e->getMessage()], 500);
});

register_shutdown_function(static function (): void {
    $e = error_get_last();
    if ($e !== null && in_array($e['type'], [E_ERROR, E_PARSE, E_CORE_ERROR, E_COMPILE_ERROR, E_USER_ERROR], true)) {
        if (!headers_sent()) {
            http_response_code(500);
            header('Content-Type: application/json; charset=utf-8');
        }
        echo json_encode(['ok' => false, 'err' => 'fatal: ' . $e['message']], JSON_UNESCAPED_UNICODE);
    }
});

// 口令：优先 .fileapi_pw 文件（一行），否则用常量
$password = is_file(PW_FILE) ? trim((string)file_get_contents(PW_FILE)) : API_PASSWORD;
if ($password === '') {
    respond(['ok' => false, 'err' => '服务器未设置口令（API_PASSWORD / .fileapi_pw）'], 500);
}
$given = givenPassword();
if ($given === '' || !hash_equals($password, $given)) {
    header('WWW-Authenticate: Basic realm="Manual File API", charset="UTF-8"');
    fail('口令错误或缺失（X-Auth-Password 头 / Basic 认证 / pw 参数）', 401);
}

$act = strtolower(trim(param('act', 'help')));
switch ($act) {
    case 'list':
        actionList();
        break;
    case 'upload':
        actionUpload();
        break;
    case 'mkdir':
        actionMkdir();
        break;
    case 'delete':
        actionDelete();
        break;
    case 'info':
        actionInfo();
        break;
    case 'help':
        actionHelp();
        break;
    default:
        fail('未知 act：' . $act . '（可用：list/upload/mkdir/delete/info/help）', 400);
}
