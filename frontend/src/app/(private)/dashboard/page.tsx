import CalendarCard from '@/components/dashboard/CalendarCard';
import AfterFiveCard from '@/components/dashboard/AfterFiveCard';
import TasksCard from '@/components/dashboard/TasksCard';
import RemindersCard from '@/components/dashboard/RemindersCard';
import FocusTimerCard from '@/components/dashboard/FocusTimerCard';
import SystemHealthCard from '@/components/dashboard/SystemHealthCard';
import FinanceSnapshotCard from '@/components/dashboard/FinanceSnapshotCard';
import ContextCard from '@/components/dashboard/ContextCard';
import TemperatureCard from '@/components/dashboard/TemperatureCard';
import ProgressCard from '@/components/dashboard/ProgressCard';
import AnnouncementHistoryCard from '@/components/dashboard/AnnouncementHistoryCard';
import SelfcareTodayCard from '@/components/dashboard/SelfcareTodayCard';

export default function DashboardPage() {
  return (
    <div>
      <h1 className="text-2xl font-bold mb-6">Today</h1>
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
        <CalendarCard />
        <TasksCard />
        <RemindersCard />
        <SelfcareTodayCard />
        <AfterFiveCard />
        <FocusTimerCard />
        <ProgressCard />
        <AnnouncementHistoryCard />
        <SystemHealthCard />
        <ContextCard />
        <TemperatureCard />
        <FinanceSnapshotCard />
      </div>
    </div>
  );
}
