#ifndef _MANUS_SDK_CLIENT_HPP_
#define _MANUS_SDK_CLIENT_HPP_

#include "ManusSDK.h"
#include <atomic>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

// Windows sockets
#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#endif

enum class ConnectionType : int
{
    Invalid = 0,
    Integrated,
    Local,
    Remote
};

struct SkeletonFrame
{
    uint32_t gloveId = 0;
    Side side = Side::Side_Invalid;
    std::vector<SkeletonNode> nodes;
    std::vector<NodeInfo> nodeInfo;
    uint64_t publishTimeMs = 0;
};

class ManusSdkClient
{
public:
    ManusSdkClient();
    ~ManusSdkClient();

    bool Initialize();
    bool Connect();
    bool Run();
    void ShutDown();

    static void OnRawSkeletonStreamCallback(const SkeletonStreamInfo* const p_Info);
    static void OnLandscapeCallback(const Landscape* const p_Landscape);

private:
    bool InitializeSDK();
    bool RegisterCallbacks();
    bool InitializeUdp();
    void RunTrackerListener();
    void FeedTrackerFromJson(const std::string& p_Json);
    void PumpSkeletons();
    void SendFrame(const SkeletonFrame& p_Frame, uint64_t p_NowMs);
    bool ResolveGloveSide(uint32_t p_GloveId, Side& p_OutSide);
    std::string BoneName(const NodeInfo& p_Info);
    void LoadConfigFromEnv();

    static ManusSdkClient* s_Instance;

    std::atomic<bool> m_Running{true};
    ConnectionType m_ConnectionType = ConnectionType::Local;

    // Latest skeleton data (written by SDK callback thread)
    std::mutex m_SkeletonMutex;
    std::vector<SkeletonFrame> m_NextSkeletons;
    bool m_NewSkeletonData = false;

    // Cache of node info arrays per glove (fetched on demand)
    std::mutex m_NodeInfoMutex;
    std::vector<std::pair<uint32_t, std::vector<NodeInfo>>> m_NodeInfoCache;

    // UDP output socket (JSON skeleton frames → backend)
    SOCKET m_OutSocket = INVALID_SOCKET;
    sockaddr_in m_OutAddr{};

    // UDP input socket (Vive tracker poses → fed into Manus)
    SOCKET m_TrackerSocket = INVALID_SOCKET;
    std::thread m_TrackerThread;

    // Config (loaded from env)
    std::string m_OutHost = "127.0.0.1";
    uint16_t m_OutPort = 9001;
    uint16_t m_TrackerInPort = 9002;
    int m_SendIntervalMs = 16;   // ~60 Hz
    bool m_EnableTrackerFeed = true;

    uint32_t m_FrameCounter = 0;

    // Resolved from the landscape stream: the Manus user id whose profile
    // holds the Dashboard-calibrated TrackerOffsets. Vive tracker data is
    // forwarded to Core with this id so the offset is actually applied.
    std::atomic<uint32_t> m_ManusUserId{0};
    std::atomic<bool> m_LoggedTrackerTypes{false};
};

#endif
