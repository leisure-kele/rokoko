// ManusSdkClient.cpp
// Standalone headless client that connects to Manus Core, pulls the raw
// skeleton stream in world coordinates, and forwards each frame as JSON via
// UDP to the Node.js backend (matches the packet format of
// backend/lib/manus-service.js on UDP:9001).
//
// Optional: the client also opens a UDP listener (default 9002) for Vive
// tracker poses produced by scripts/vive_tracker_reader.py. Each pose is fed
// into Manus Core via CoreSdk_SendDataForTrackers, which the Core solver uses
// to produce world-space hand positions (tracker-to-glove transform).
//
// The client is meant to run as a child process of the Node backend (see
// backend/lib/manus-sdk-service.js). All logs go to stdout/stderr, and the
// JSON payload over UDP:9001 is identical to what ManusDataExporter.cs emits.

#include "ManusSdkClient.hpp"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <sstream>
#include <string>
#include <thread>

#ifdef _WIN32
#define NOMINMAX
#define WIN32_LEAN_AND_MEAN
#include <Windows.h>
#ifdef max
#undef max
#endif
#ifdef min
#undef min
#endif
#pragma comment(lib, "Ws2_32.lib")
#endif

ManusSdkClient* ManusSdkClient::s_Instance = nullptr;

// ---------------------------------------------------------------------------
// logging helpers (stdout is parsed by Node; stderr is passed through)
// ---------------------------------------------------------------------------
static void logInfo(const std::string& msg)  { std::cout << "INFO: "  << msg << std::endl; }
static void logWarn(const std::string& msg)  { std::cerr << "WARN: "  << msg << std::endl; }
static void logError(const std::string& msg) { std::cerr << "ERROR: " << msg << std::endl; }

// ---------------------------------------------------------------------------
// console / signal setup
// ---------------------------------------------------------------------------
#ifdef _WIN32
static BOOL WINAPI ConsoleCtrlHandler(DWORD p_CtrlType)
{
    switch (p_CtrlType)
    {
    case CTRL_C_EVENT:
    case CTRL_BREAK_EVENT:
    case CTRL_CLOSE_EVENT:
    case CTRL_LOGOFF_EVENT:
    case CTRL_SHUTDOWN_EVENT:
        CoreSdk_ShutDown();
        return TRUE;
    default:
        return FALSE;
    }
}

static void setupWindowsConsole()
{
    SetConsoleOutputCP(CP_UTF8);
    SetConsoleCP(CP_UTF8);
    SetConsoleCtrlHandler(ConsoleCtrlHandler, TRUE);
}

static void initWinsock()
{
    WSADATA wsa;
    WSAStartup(MAKEWORD(2, 2), &wsa);
}

static void shutdownWinsock()
{
    WSACleanup();
}
#else
static void setupWindowsConsole() {}
static void initWinsock() {}
static void shutdownWinsock() {}
#endif

// ---------------------------------------------------------------------------
// ManusSdkClient
// ---------------------------------------------------------------------------
ManusSdkClient::ManusSdkClient()
{
    s_Instance = this;
}

ManusSdkClient::~ManusSdkClient()
{
    s_Instance = nullptr;
}

void ManusSdkClient::LoadConfigFromEnv()
{
    const char* mode = std::getenv("MANUS_CONNECTION_MODE");
    if (mode)
    {
        std::string v = mode;
        std::transform(v.begin(), v.end(), v.begin(), ::tolower);
        if (v == "integrated") m_ConnectionType = ConnectionType::Integrated;
        else if (v == "remote") m_ConnectionType = ConnectionType::Remote;
        else                    m_ConnectionType = ConnectionType::Local;
    }

    if (const char* h = std::getenv("MANUS_OUT_HOST"))  m_OutHost = h;
    if (const char* p = std::getenv("MANUS_OUT_PORT"))  m_OutPort = static_cast<uint16_t>(std::atoi(p));
    if (const char* p = std::getenv("MANUS_TRACKER_IN_PORT")) m_TrackerInPort = static_cast<uint16_t>(std::atoi(p));

    if (const char* r = std::getenv("MANUS_SEND_RATE"))
    {
        int rate = std::atoi(r);
        if (rate > 0) m_SendIntervalMs = (std::max)(1, 1000 / rate);
    }

    if (const char* f = std::getenv("MANUS_TRACKER_FEED"))
    {
        m_EnableTrackerFeed = (std::string(f) != "0");
    }
}

bool ManusSdkClient::Initialize()
{
    LoadConfigFromEnv();
    setupWindowsConsole();
    initWinsock();

    if (!InitializeSDK())     return false;
    if (!InitializeUdp())     return false;
    return true;
}

bool ManusSdkClient::InitializeSDK()
{
    SDKReturnCode r;
    if (m_ConnectionType == ConnectionType::Integrated)
    {
        r = CoreSdk_InitializeIntegrated();
    }
    else
    {
        r = CoreSdk_InitializeCore();
    }
    if (r != SDKReturnCode::SDKReturnCode_Success)
    {
        logError("CoreSdk_Initialize failed: " + std::to_string((int)r));
        return false;
    }

    if (!RegisterCallbacks()) return false;

    // Unity-compatible coordinate system: left-handed, Y-up, Z-forward (from
    // viewer), meters. p_UseWorldCoordinates=true so bone transforms are
    // resolved to world space — callers get hand palm pose + finger joints
    // already transformed, no additional math required on the client side.
    CoordinateSystemVUH vuh;
    CoordinateSystemVUH_Init(&vuh);
    vuh.handedness = Side::Side_Left;
    vuh.up         = AxisPolarity::AxisPolarity_PositiveY;
    vuh.view       = AxisView::AxisView_ZFromViewer;
    vuh.unitScale  = 1.0f; // meters

    const SDKReturnCode cr = CoreSdk_InitializeCoordinateSystemWithVUH(vuh, true);
    if (cr != SDKReturnCode::SDKReturnCode_Success)
    {
        logError("CoreSdk_InitializeCoordinateSystemWithVUH failed: " + std::to_string((int)cr));
        return false;
    }

    logInfo("Manus SDK initialized (world coords, Unity-compatible: LH/Y-up/Z-forward)");
    return true;
}

bool ManusSdkClient::RegisterCallbacks()
{
    const SDKReturnCode r =
        CoreSdk_RegisterCallbackForRawSkeletonStream(&ManusSdkClient::OnRawSkeletonStreamCallback);
    if (r != SDKReturnCode::SDKReturnCode_Success)
    {
        logError("RegisterCallbackForRawSkeletonStream failed: " + std::to_string((int)r));
        return false;
    }

    // Subscribe to the landscape stream so we can pick up the Manus user id
    // that owns the Dashboard-calibrated tracker offsets. Without a matching
    // userId, CoreSdk_SendDataForTrackers won't apply the stored offset.
    const SDKReturnCode rl =
        CoreSdk_RegisterCallbackForLandscapeStream(&ManusSdkClient::OnLandscapeCallback);
    if (rl != SDKReturnCode::SDKReturnCode_Success)
    {
        logWarn("RegisterCallbackForLandscapeStream failed: " + std::to_string((int)rl)
                + " — falling back to userId=0 for tracker forwarding");
    }
    return true;
}

bool ManusSdkClient::InitializeUdp()
{
    m_OutSocket = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (m_OutSocket == INVALID_SOCKET)
    {
        logError("UDP out socket() failed");
        return false;
    }

    std::memset(&m_OutAddr, 0, sizeof(m_OutAddr));
    m_OutAddr.sin_family = AF_INET;
    m_OutAddr.sin_port   = htons(m_OutPort);
    inet_pton(AF_INET, m_OutHost.c_str(), &m_OutAddr.sin_addr);

    logInfo("UDP out: " + m_OutHost + ":" + std::to_string(m_OutPort));

    if (m_EnableTrackerFeed)
    {
        m_TrackerSocket = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        if (m_TrackerSocket == INVALID_SOCKET)
        {
            logWarn("Tracker-in socket() failed; tracker feed disabled");
            m_EnableTrackerFeed = false;
        }
        else
        {
            sockaddr_in bindAddr{};
            bindAddr.sin_family      = AF_INET;
            bindAddr.sin_port        = htons(m_TrackerInPort);
            bindAddr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

            if (bind(m_TrackerSocket, (sockaddr*)&bindAddr, sizeof(bindAddr)) != 0)
            {
                logWarn("Tracker-in bind(" + std::to_string(m_TrackerInPort) + ") failed; tracker feed disabled");
                m_EnableTrackerFeed = false;
            }
            else
            {
                logInfo("UDP tracker-in: 127.0.0.1:" + std::to_string(m_TrackerInPort));
                m_TrackerThread = std::thread(&ManusSdkClient::RunTrackerListener, this);
            }
        }
    }

    return true;
}

bool ManusSdkClient::Connect()
{
    if (m_ConnectionType == ConnectionType::Integrated)
    {
        logInfo("Integrated mode — no external Core connection needed");
        return true;
    }

    const bool local = (m_ConnectionType == ConnectionType::Local);

    for (int attempt = 0; attempt < 60 && m_Running; ++attempt)
    {
        SDKReturnCode r = CoreSdk_LookForHosts(1, local);
        if (r == SDKReturnCode::SDKReturnCode_Success)
        {
            uint32_t n = 0;
            if (CoreSdk_GetNumberOfAvailableHostsFound(&n) == SDKReturnCode::SDKReturnCode_Success && n > 0)
            {
                std::vector<ManusHost> hosts(n);
                if (CoreSdk_GetAvailableHostsFound(hosts.data(), n) == SDKReturnCode::SDKReturnCode_Success)
                {
                    SDKReturnCode cr = CoreSdk_ConnectToHost(hosts[0]);
                    if (cr != SDKReturnCode::SDKReturnCode_NotConnected)
                    {
                        logInfo(std::string("Connected to Manus Core: ") + hosts[0].hostName);
                        return true;
                    }
                }
            }
        }

        logWarn("Manus Core not found yet — retrying in 1s (attempt " + std::to_string(attempt + 1) + ")");
        std::this_thread::sleep_for(std::chrono::seconds(1));
    }

    logError("Failed to connect to Manus Core");
    return false;
}

bool ManusSdkClient::Run()
{
    // Enable automatic hand motion: if a tracker is registered (via
    // CoreSdk_SendDataForTrackers), Core uses it for world positioning;
    // otherwise it falls back to IMU orientation.
    CoreSdk_SetRawSkeletonHandMotion(HandMotion::HandMotion_Auto);

    auto lastSend = std::chrono::steady_clock::now();

    while (m_Running)
    {
        PumpSkeletons();

        auto now      = std::chrono::steady_clock::now();
        auto sinceMs  = std::chrono::duration_cast<std::chrono::milliseconds>(now - lastSend).count();
        if (sinceMs < m_SendIntervalMs)
        {
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
            continue;
        }
        lastSend = now;
    }

    return true;
}

void ManusSdkClient::ShutDown()
{
    m_Running = false;

    if (m_TrackerThread.joinable())
    {
        // unblock recvfrom by closing the socket
        if (m_TrackerSocket != INVALID_SOCKET)
        {
#ifdef _WIN32
            closesocket(m_TrackerSocket);
#else
            close(m_TrackerSocket);
#endif
            m_TrackerSocket = INVALID_SOCKET;
        }
        m_TrackerThread.join();
    }

    if (m_OutSocket != INVALID_SOCKET)
    {
#ifdef _WIN32
        closesocket(m_OutSocket);
#else
        close(m_OutSocket);
#endif
        m_OutSocket = INVALID_SOCKET;
    }

    CoreSdk_ShutDown();
    shutdownWinsock();
}

// ---------------------------------------------------------------------------
// skeleton processing
// ---------------------------------------------------------------------------
void ManusSdkClient::OnRawSkeletonStreamCallback(const SkeletonStreamInfo* const p_Info)
{
    if (!s_Instance || !p_Info) return;

    std::vector<SkeletonFrame> frames;
    frames.reserve(p_Info->skeletonsCount);

    for (uint32_t i = 0; i < p_Info->skeletonsCount; ++i)
    {
        SkeletonFrame f{};
        RawSkeletonInfo info{};
        if (CoreSdk_GetRawSkeletonInfo(i, &info) != SDKReturnCode::SDKReturnCode_Success)
            continue;

        f.gloveId = info.gloveId;
        f.publishTimeMs = p_Info->publishTime.time;
        f.nodes.resize(info.nodesCount);
        if (info.nodesCount > 0)
        {
            if (CoreSdk_GetRawSkeletonData(i, f.nodes.data(), info.nodesCount)
                != SDKReturnCode::SDKReturnCode_Success)
            {
                continue;
            }
        }
        frames.push_back(std::move(f));
    }

    {
        std::lock_guard<std::mutex> lk(s_Instance->m_SkeletonMutex);
        s_Instance->m_NextSkeletons   = std::move(frames);
        s_Instance->m_NewSkeletonData = true;
    }
}

void ManusSdkClient::OnLandscapeCallback(const Landscape* const p_Landscape)
{
    if (!s_Instance || !p_Landscape) return;

    // Prefer a user that actually has a hand tracker offset configured
    // (TrackerOffsetType_LeftHandTrackerToWrist / RightHandTrackerToWrist) —
    // that's the one Dashboard wrote the alignment into. Fall back to the
    // first user, then to 0.
    uint32_t chosen = 0;
    bool found = false;

    for (uint32_t i = 0; i < p_Landscape->users.userCount && !found; ++i)
    {
        const UserLandscapeData& u = p_Landscape->users.users[i];
        const auto& offs = u.profile.trackerOffsets;
        for (uint32_t j = 0; j < TrackerOffsetType_MAX_SIZE; ++j)
        {
            if (offs[j].entryType == TrackerOffsetType_LeftHandTrackerToWrist
                || offs[j].entryType == TrackerOffsetType_RightHandTrackerToWrist)
            {
                chosen = u.id;
                found  = true;
                break;
            }
        }
    }

    if (!found && p_Landscape->users.userCount > 0)
    {
        chosen = p_Landscape->users.users[0].id;
        found  = true;
    }

    const uint32_t prev = s_Instance->m_ManusUserId.exchange(chosen);
    if (prev != chosen)
    {
        logInfo("Manus user id for tracker forwarding: " + std::to_string(chosen)
                + (found ? " (has Dashboard tracker-to-wrist offset)" : ""));
    }
}

bool ManusSdkClient::ResolveGloveSide(uint32_t p_GloveId, Side& p_OutSide)
{
    GloveLandscapeData glove{};
    if (CoreSdk_GetDataForGlove_UsingGloveId(p_GloveId, &glove) != SDKReturnCode::SDKReturnCode_Success)
        return false;
    p_OutSide = glove.side;
    return true;
}

std::string ManusSdkClient::BoneName(const NodeInfo& p_Info)
{
    auto sideStr = [](Side s) -> const char* {
        switch (s) {
        case Side::Side_Left:   return "l";
        case Side::Side_Right:  return "r";
        case Side::Side_Center: return "c";
        default:                return "x";
        }
    };
    auto chainStr = [](ChainType c) -> const char* {
        switch (c) {
        case ChainType::ChainType_Hand:         return "hand";
        case ChainType::ChainType_FingerThumb:  return "thumb";
        case ChainType::ChainType_FingerIndex:  return "index";
        case ChainType::ChainType_FingerMiddle: return "middle";
        case ChainType::ChainType_FingerRing:   return "ring";
        case ChainType::ChainType_FingerPinky:  return "pinky";
        case ChainType::ChainType_Arm:          return "arm";
        case ChainType::ChainType_Shoulder:     return "shoulder";
        case ChainType::ChainType_Head:         return "head";
        case ChainType::ChainType_Neck:         return "neck";
        case ChainType::ChainType_Spine:        return "spine";
        case ChainType::ChainType_Pelvis:       return "pelvis";
        case ChainType::ChainType_Leg:          return "leg";
        case ChainType::ChainType_Foot:         return "foot";
        case ChainType::ChainType_Toe:          return "toe";
        default:                                return "unknown";
        }
    };
    auto jointStr = [](FingerJointType j) -> const char* {
        switch (j) {
        case FingerJointType::FingerJointType_Metacarpal:   return "metacarpal";
        case FingerJointType::FingerJointType_Proximal:     return "proximal";
        case FingerJointType::FingerJointType_Intermediate: return "intermediate";
        case FingerJointType::FingerJointType_Distal:       return "distal";
        case FingerJointType::FingerJointType_Tip:          return "tip";
        default:                                            return "";
        }
    };

    std::string name = std::string(sideStr(p_Info.side)) + "_" + chainStr(p_Info.chainType);
    const char* jn = jointStr(p_Info.fingerJointType);
    if (jn && jn[0]) {
        name += std::string("_") + jn;
    }
    return name;
}

void ManusSdkClient::PumpSkeletons()
{
    std::vector<SkeletonFrame> frames;
    {
        std::lock_guard<std::mutex> lk(m_SkeletonMutex);
        if (!m_NewSkeletonData) return;
        frames = std::move(m_NextSkeletons);
        m_NewSkeletonData = false;
    }

    const uint64_t nowMs = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch()).count());

    for (auto& f : frames)
    {
        // resolve node info (per glove) — cached after the first lookup
        {
            std::lock_guard<std::mutex> lk(m_NodeInfoMutex);
            bool have = false;
            for (auto& kv : m_NodeInfoCache)
            {
                if (kv.first == f.gloveId) { f.nodeInfo = kv.second; have = true; break; }
            }
            if (!have)
            {
                uint32_t count = 0;
                if (CoreSdk_GetRawSkeletonNodeCount(f.gloveId, count) == SDKReturnCode::SDKReturnCode_Success
                    && count > 0 && count == f.nodes.size())
                {
                    std::vector<NodeInfo> info(count);
                    if (CoreSdk_GetRawSkeletonNodeInfoArray(f.gloveId, info.data(), count)
                        == SDKReturnCode::SDKReturnCode_Success)
                    {
                        f.nodeInfo = info;
                        m_NodeInfoCache.emplace_back(f.gloveId, std::move(info));
                    }
                }
            }
        }

        if (f.side == Side::Side_Invalid) ResolveGloveSide(f.gloveId, f.side);
        SendFrame(f, nowMs);
    }

    if (++m_FrameCounter % 300 == 0)
    {
        logInfo("Forwarded " + std::to_string(m_FrameCounter) + " skeleton frames");
    }
}

void ManusSdkClient::SendFrame(const SkeletonFrame& p_Frame, uint64_t p_NowMs)
{
    if (p_Frame.nodes.empty() || m_OutSocket == INVALID_SOCKET) return;

    const char* handStr = "unknown";
    if      (p_Frame.side == Side::Side_Left)  handStr = "left";
    else if (p_Frame.side == Side::Side_Right) handStr = "right";

    std::ostringstream os;
    os.setf(std::ios::fixed);
    os.precision(4);

    os << "{\"type\":\"manus_skeleton\",\"hand\":\"" << handStr
       << "\",\"source\":\"manus_sdk\""
       << ",\"gloveId\":" << p_Frame.gloveId
       << ",\"timestamp\":" << p_NowMs
       << ",\"bones\":[";

    const size_t n = p_Frame.nodes.size();
    for (size_t i = 0; i < n; ++i)
    {
        const auto& node = p_Frame.nodes[i];
        const auto& pos  = node.transform.position;
        const auto& rot  = node.transform.rotation;

        std::string name;
        if (i < p_Frame.nodeInfo.size())
        {
            name = BoneName(p_Frame.nodeInfo[i]);
        }
        else
        {
            name = "node_" + std::to_string(node.id);
        }

        if (i > 0) os << ",";
        os << "{\"name\":\"" << name << "\","
           << "\"pos\":["  << pos.x << "," << pos.y << "," << pos.z << "],"
           << "\"rot\":["  << rot.x << "," << rot.y << "," << rot.z << "," << rot.w << "]}";
    }

    os << "]}";

    const std::string payload = os.str();
    sendto(m_OutSocket, payload.data(), static_cast<int>(payload.size()), 0,
           (sockaddr*)&m_OutAddr, sizeof(m_OutAddr));
}

// ---------------------------------------------------------------------------
// Vive tracker feed-in (UDP → CoreSdk_SendDataForTrackers)
// ---------------------------------------------------------------------------
//
// Incoming JSON format (from scripts/vive_tracker_reader.py):
//   {"type":"pose","role":"left_hand" | "right_hand" | ...,
//    "position":{"x":...,"y":...,"z":...},
//    "orientation":{"x":...,"y":...,"z":...,"w":...}, ...}
//
// The tracker id we register with Manus Core is "vive_<role>". In Manus
// Dashboard, assign this tracker to the corresponding glove skeleton to enable
// tracker-to-glove transform. Core then applies the tracker pose to the hand
// root when producing the skeleton stream.

static bool parseJsonNumber(const std::string& s, const std::string& key, float& out)
{
    auto pos = s.find("\"" + key + "\"");
    if (pos == std::string::npos) return false;
    pos = s.find(':', pos);
    if (pos == std::string::npos) return false;
    try { out = std::stof(s.substr(pos + 1)); }
    catch (...) { return false; }
    return true;
}

static bool parseJsonVec3(const std::string& s, const std::string& key, float& x, float& y, float& z)
{
    auto pos = s.find("\"" + key + "\"");
    if (pos == std::string::npos) return false;
    auto open = s.find('{', pos);
    auto close = s.find('}', open);
    if (open == std::string::npos || close == std::string::npos) return false;
    std::string sub = s.substr(open, close - open + 1);
    return parseJsonNumber(sub, "x", x)
        && parseJsonNumber(sub, "y", y)
        && parseJsonNumber(sub, "z", z);
}

static bool parseJsonQuat(const std::string& s, const std::string& key,
                          float& x, float& y, float& z, float& w)
{
    auto pos = s.find("\"" + key + "\"");
    if (pos == std::string::npos) return false;
    auto open = s.find('{', pos);
    auto close = s.find('}', open);
    if (open == std::string::npos || close == std::string::npos) return false;
    std::string sub = s.substr(open, close - open + 1);
    return parseJsonNumber(sub, "x", x)
        && parseJsonNumber(sub, "y", y)
        && parseJsonNumber(sub, "z", z)
        && parseJsonNumber(sub, "w", w);
}

static std::string parseJsonString(const std::string& s, const std::string& key)
{
    auto kp = s.find("\"" + key + "\"");
    if (kp == std::string::npos) return {};
    auto colon = s.find(':', kp);
    if (colon == std::string::npos) return {};
    auto q1 = s.find('"', colon);
    if (q1 == std::string::npos) return {};
    auto q2 = s.find('"', q1 + 1);
    if (q2 == std::string::npos) return {};
    return s.substr(q1 + 1, q2 - q1 - 1);
}

// Map Python-side role to Manus TrackerType so Core can look up the
// matching TrackerOffset in the user profile. Without this, Dashboard's
// Vive↔Manus alignment is stored but never applied — Core has no way
// to tell an incoming TrackerType_Unknown pose is meant for a wrist.
//
// vive_tracker_reader.py 发出的 role 是 left_wrist / right_wrist / chest；
// 同时兼容 left_hand / right_hand 等别名，以防其他上游命名。
static TrackerType TrackerTypeFromRole(const std::string& p_Role)
{
    if (p_Role.find("left_wrist")  != std::string::npos
        || p_Role.find("left_hand") != std::string::npos
        || p_Role == "left")  return TrackerType::TrackerType_LeftHand;
    if (p_Role.find("right_wrist") != std::string::npos
        || p_Role.find("right_hand") != std::string::npos
        || p_Role == "right") return TrackerType::TrackerType_RightHand;
    if (p_Role.find("head")       != std::string::npos
        || p_Role.find("chest")   != std::string::npos) return TrackerType::TrackerType_Head;
    if (p_Role.find("waist")      != std::string::npos
        || p_Role.find("hip")     != std::string::npos) return TrackerType::TrackerType_Waist;
    if (p_Role.find("left_foot")  != std::string::npos) return TrackerType::TrackerType_LeftFoot;
    if (p_Role.find("right_foot") != std::string::npos) return TrackerType::TrackerType_RightFoot;
    return TrackerType::TrackerType_Unknown;
}

void ManusSdkClient::FeedTrackerFromJson(const std::string& p_Json)
{
    const std::string role = parseJsonString(p_Json, "role");
    if (role.empty()) return;

    float px, py, pz;
    float qx, qy, qz, qw;
    if (!parseJsonVec3(p_Json, "position", px, py, pz))         return;
    if (!parseJsonQuat(p_Json, "orientation", qx, qy, qz, qw))  return;

    TrackerData td{};
    const std::string trackerId = "vive_" + role;
#ifdef _WIN32
    strncpy_s(td.trackerId.id, sizeof(td.trackerId.id), trackerId.c_str(), _TRUNCATE);
#else
    std::strncpy(td.trackerId.id, trackerId.c_str(), sizeof(td.trackerId.id) - 1);
#endif

    td.userId       = m_ManusUserId;
    td.isHmd        = false;
    td.trackerType  = TrackerTypeFromRole(role);
    td.position.x   = px; td.position.y = py; td.position.z = pz;
    td.rotation.x   = qx; td.rotation.y = qy; td.rotation.z = qz; td.rotation.w = qw;
    td.quality      = TrackingQuality::TrackingQuality_Trackable;

    CoreSdk_SendDataForTrackers(&td, 1);

    if (!m_LoggedTrackerTypes)
    {
        logInfo("First Vive tracker forwarded — role=" + role
                + ", trackerType=" + std::to_string((int)td.trackerType)
                + ", userId=" + std::to_string(td.userId));
        m_LoggedTrackerTypes = true;
    }
}

void ManusSdkClient::RunTrackerListener()
{
    char buf[4096];
    while (m_Running && m_TrackerSocket != INVALID_SOCKET)
    {
        sockaddr_in from{};
        int fromLen = sizeof(from);
        int n = recvfrom(m_TrackerSocket, buf, sizeof(buf) - 1, 0,
                         (sockaddr*)&from, &fromLen);
        if (n <= 0) { continue; }
        buf[n] = '\0';
        FeedTrackerFromJson(std::string(buf, n));
    }
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------
int main()
{
    logInfo("manus_sdk_client starting...");

    ManusSdkClient client;
    if (!client.Initialize())
    {
        logError("Initialization failed.");
        client.ShutDown();
        return 1;
    }

    if (!client.Connect())
    {
        client.ShutDown();
        return 2;
    }

    logInfo("Streaming Manus skeleton → UDP. Press Ctrl+C to stop.");
    client.Run();
    client.ShutDown();
    return 0;
}
