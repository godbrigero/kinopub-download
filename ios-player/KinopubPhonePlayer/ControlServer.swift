import Darwin
import Foundation

final class ControlServer: NSObject {
    var onStatusText: ((String) -> Void)?
    var onWorkerConnected: ((String) -> Void)?
    var onWorkerDisconnected: ((String) -> Void)?

    private let browser = NetServiceBrowser()
    private let serviceType = "_kinopub-worker._tcp."
    private let domain = "local."

    private var hasStarted = false
    private var resolvedHostsByServiceName: [String: String] = [:]
    private var discoveredServices: [String: NetService] = [:]
    private var connectedServiceName: String?

    override init() {
        super.init()
        browser.delegate = self
    }

    func start() {
        guard !hasStarted else { return }
        hasStarted = true
        onStatusText?("Scanning for Kinopub Pi")
        browser.searchForServices(ofType: serviceType, inDomain: domain)
    }

    func restart() {
        stop()
        start()
    }

    func stop() {
        guard hasStarted else { return }
        hasStarted = false
        browser.stop()
        for service in discoveredServices.values {
            service.stop()
            service.delegate = nil
        }
        discoveredServices.removeAll()
        if let connectedServiceName, let host = resolvedHostsByServiceName[connectedServiceName] {
            onWorkerDisconnected?(host)
        }
        connectedServiceName = nil
        resolvedHostsByServiceName.removeAll()
    }

    private func handleResolvedService(_ service: NetService) {
        let record = service.txtRecordData().flatMap(NetService.dictionary(fromTXTRecord:))
        let hostFromTXT = record?["host"].flatMap { String(data: $0, encoding: .utf8) }
        let host = hostFromTXT ?? sanitizedHostName(service.hostName) ?? firstIPAddress(from: service.addresses)

        guard let host else {
            onStatusText?("Found worker service but could not resolve its host")
            return
        }

        resolvedHostsByServiceName[service.name] = host
        connectedServiceName = service.name
        onStatusText?("Found \(service.name) on \(host)")
        onWorkerConnected?(host)
    }

    private func sanitizedHostName(_ hostName: String?) -> String? {
        guard let hostName, !hostName.isEmpty else { return nil }
        return hostName.hasSuffix(".") ? String(hostName.dropLast()) : hostName
    }

    private func firstIPAddress(from addresses: [Data]?) -> String? {
        guard let addresses else { return nil }

        for addressData in addresses {
            let ip: String? = addressData.withUnsafeBytes { rawBuffer in
                guard let baseAddress = rawBuffer.baseAddress else {
                    return nil
                }
                let sockaddrPtr = baseAddress.assumingMemoryBound(to: sockaddr.self)
                switch Int32(sockaddrPtr.pointee.sa_family) {
                case AF_INET:
                    var address = baseAddress.assumingMemoryBound(to: sockaddr_in.self).pointee.sin_addr
                    var buffer = [CChar](repeating: 0, count: Int(INET_ADDRSTRLEN))
                    guard inet_ntop(AF_INET, &address, &buffer, socklen_t(INET_ADDRSTRLEN)) != nil else {
                        return nil
                    }
                    return String(cString: buffer)
                case AF_INET6:
                    var address = baseAddress.assumingMemoryBound(to: sockaddr_in6.self).pointee.sin6_addr
                    var buffer = [CChar](repeating: 0, count: Int(INET6_ADDRSTRLEN))
                    guard inet_ntop(AF_INET6, &address, &buffer, socklen_t(INET6_ADDRSTRLEN)) != nil else {
                        return nil
                    }
                    return String(cString: buffer)
                default:
                    return nil
                }
            }

            if let ip, ip != "::1", ip != "127.0.0.1" {
                return ip
            }
        }

        return nil
    }
}

extension ControlServer: NetServiceBrowserDelegate {
    func netServiceBrowserWillSearch(_ browser: NetServiceBrowser) {
        onStatusText?("Browsing the Kinopub Pi hotspot")
    }

    func netServiceBrowser(_ browser: NetServiceBrowser, didNotSearch errorDict: [String: NSNumber]) {
        let code = errorDict["NSNetServicesErrorCode"]?.intValue ?? -1
        onStatusText?("Discovery failed (\(code))")
    }

    func netServiceBrowser(_ browser: NetServiceBrowser, didFind service: NetService, moreComing: Bool) {
        discoveredServices[service.name] = service
        service.delegate = self
        service.resolve(withTimeout: 5)
        if !moreComing {
            onStatusText?("Resolving worker service")
        }
    }

    func netServiceBrowser(_ browser: NetServiceBrowser, didRemove service: NetService, moreComing: Bool) {
        discoveredServices.removeValue(forKey: service.name)
        service.stop()
        service.delegate = nil

        if connectedServiceName == service.name {
            let host = resolvedHostsByServiceName.removeValue(forKey: service.name)
            connectedServiceName = nil
            if let host {
                onWorkerDisconnected?(host)
            }
            onStatusText?("Worker went offline")
        }

        if !moreComing && connectedServiceName == nil {
            onStatusText?("No Kinopub Pi worker found yet")
        }
    }

    func netServiceBrowserDidStopSearch(_ browser: NetServiceBrowser) {
        if hasStarted {
            onStatusText?("Discovery stopped")
        }
    }
}

extension ControlServer: NetServiceDelegate {
    func netServiceDidResolveAddress(_ sender: NetService) {
        handleResolvedService(sender)
    }

    func netService(_ sender: NetService, didNotResolve errorDict: [String: NSNumber]) {
        let code = errorDict["NSNetServicesErrorCode"]?.intValue ?? -1
        onStatusText?("Worker resolve failed (\(code))")
    }
}
