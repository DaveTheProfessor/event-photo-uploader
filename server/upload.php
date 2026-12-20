<?php
declare(strict_types=1);
// Only this endpoint belongs in the web root. Configuration and images must be outside it.
header('Content-Type: application/json');
header('Cache-Control: no-store');
function fail(int $status, string $code): never {
    http_response_code($status);
    echo json_encode(['ok' => false, 'error' => $code]);
    exit;
}
if ($_SERVER['REQUEST_METHOD'] !== 'POST') fail(405, 'method');
$configPath = getenv('EVENT_UPLOAD_CONFIG');
if (!$configPath || !is_file($configPath)) fail(503, 'not_configured');
$config = require $configPath;
$token = $config['token'] ?? '';
$auth = $_SERVER['HTTP_AUTHORIZATION'] ?? '';
if (strlen($token) < 32 || !hash_equals('Bearer ' . $token, $auth)) fail(401, 'unauthorized');
if (($_SERVER['CONTENT_LENGTH'] ?? 0) > 1500000) fail(413, 'size');
$raw = file_get_contents('php://input', false, null, 0, 1500001);
if ($raw === false || strlen($raw) > 1500000) fail(413, 'size');
$body = json_decode($raw, true);
if (!is_array($body)) fail(400, 'json');
$event = $body['event'] ?? '';
$number = $body['file_number'] ?? '';
$digest = $body['sha256'] ?? '';
$encoded = $body['image_base64'] ?? '';
foreach ([$event, $number, $digest, $encoded] as $value) {
    if (!is_string($value)) fail(400, 'fields');
}
if (!preg_match('/\A[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\z/', $event) ||
    !preg_match('/\A[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\z/', $number)) fail(400, 'identifier');
if (!in_array($event, $config['allowed_events'] ?? [], true)) fail(403, 'event');
if (!preg_match('/\A[a-f0-9]{64}\z/', $digest)) fail(400, 'digest');
$bytes = base64_decode($encoded, true);
if ($bytes === false || strlen($bytes) > 1000000 || strlen($bytes) === 0) fail(413, 'image_size');
if (!hash_equals($digest, hash('sha256', $bytes))) fail(400, 'checksum');
$info = @getimagesizefromstring($bytes);
if (!$info || $info[2] !== IMAGETYPE_JPEG || max($info[0], $info[1]) > 1600) fail(400, 'image_format');
$root = realpath($config['storage_root'] ?? '');
$webroot = realpath($_SERVER['DOCUMENT_ROOT'] ?? '');
if (!$root || !$webroot || $root === $webroot || str_starts_with($root, $webroot . DIRECTORY_SEPARATOR)) fail(503, 'private_storage_required');
$folder = $root . DIRECTORY_SEPARATOR . $event;
if (!is_dir($folder) && !mkdir($folder, 0700, true) && !is_dir($folder)) fail(500, 'storage');
// Content-addressed versions: retries are idempotent; revised layouts do not overwrite prior ones.
$target = $folder . DIRECTORY_SEPARATOR . $number . '_' . $digest . '.jpg';
if (is_file($target)) {
    if (!hash_equals($digest, hash_file('sha256', $target))) fail(500, 'stored_checksum');
} else {
    $temporary = tempnam($folder, '.upload-');
    if (!$temporary) fail(500, 'storage');
    if (file_put_contents($temporary, $bytes, LOCK_EX) !== strlen($bytes)) {
        @unlink($temporary);
        fail(500, 'write');
    }
    chmod($temporary, 0600);
    if (!rename($temporary, $target)) { @unlink($temporary); fail(500, 'write'); }
}
echo json_encode(['ok' => true, 'sha256' => $digest, 'bytes' => strlen($bytes)]);
